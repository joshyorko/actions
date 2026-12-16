"""
Scheduler engine for the Action Server.

This module provides a full-featured embedded scheduler supporting:
- Cron expressions
- Fixed intervals
- Weekday-based schedules
- One-time schedules
- Dependency resolution between schedules
- Retry with exponential backoff
- Rate limiting (hourly/daily)
- Concurrent execution control
- Notifications (webhook/email)
"""

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from actions.server._models import Schedule, ScheduleExecution


def _get_croniter():
    """Lazy import croniter to avoid import errors if not installed."""
    try:
        from croniter import croniter

        return croniter
    except ImportError:
        raise ImportError(
            "croniter package is required for cron scheduling. "
            "Install with: pip install croniter"
        )


def _get_pytz():
    """Lazy import pytz for timezone handling."""
    try:
        import pytz

        return pytz
    except ImportError:
        # Fall back to zoneinfo from stdlib (Python 3.9+)
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo
        except ImportError:
            raise ImportError(
                "Either pytz or Python 3.9+ zoneinfo is required for timezone support."
            )


class ScheduleType:
    """Schedule type constants."""

    CRON = "cron"
    INTERVAL = "interval"
    WEEKDAY = "weekday"
    ONCE = "once"


@dataclass(frozen=True)
class _DispatchOutcome:
    """Once dispatched, a failed or uncertain effect must not be submitted again."""

    run_id: Optional[str] = None
    work_item_id: Optional[str] = None
    error: Optional[str] = None


def once_in_utc(once_at: Optional[str], zone_name: str) -> datetime:
    """Resolve an offset or a unique browser wall time without changing its date."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not once_at:
        raise ValueError("One-time schedules require a date and time")
    try:
        local = datetime.fromisoformat(once_at)
    except ValueError:
        raise ValueError("Invalid one-time schedule date and time") from None
    if local.tzinfo is not None:
        return local.astimezone(timezone.utc)
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Unknown schedule timezone") from None
    candidates = {
        local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        for fold in (0, 1)
    }
    actual = [t for t in candidates if t.astimezone(zone).replace(tzinfo=None) == local]
    if len(actual) != 1:
        raise ValueError(
            "This local time is missing or ambiguous. Choose a unique time or specify an offset."
        )
    return actual[0]


class SchedulerEngine:
    """
    Full-featured embedded scheduler.

    Supports:
    - Cron, interval, weekday, and one-time schedules
    - Dependency resolution
    - Retry with exponential backoff
    - Rate limiting
    - Concurrent execution control
    """

    def __init__(
        self,
        check_interval: float = 10.0,
        max_concurrent_global: int = 10,
    ):
        """
        Initialize the scheduler engine.

        Args:
            check_interval: How often to check for due schedules (seconds)
            max_concurrent_global: Maximum concurrent executions across all schedules
        """
        self._check_interval = check_interval
        self._max_concurrent_global = max_concurrent_global
        self._running = False
        self._task: Optional[asyncio.Task] = None

        # Track running executions per schedule
        self._running_executions: Dict[str, Set[str]] = defaultdict(set)
        self._global_running_count = 0

        # Rate limit tracker: schedule_id -> list of execution timestamps
        self._rate_limit_tracker: Dict[str, List[datetime]] = defaultdict(list)

        # Notification callbacks
        self._on_execution_complete: List[Callable] = []

        # Lock for thread safety
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Start the scheduler loop."""
        if self._running:
            log.warning("Scheduler is already running")
            return

        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        log.info(
            f"Scheduler engine started (check_interval={self._check_interval}s, "
            f"max_concurrent={self._max_concurrent_global})"
        )

    async def stop(self) -> None:
        """Stop the scheduler loop gracefully."""
        if not self._running:
            return

        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        log.info("Scheduler engine stopped")

    def is_running(self) -> bool:
        """Check if the scheduler is running."""
        return self._running

    async def _run_loop(self) -> None:
        """Main scheduler loop."""
        while self._running:
            try:
                await self._check_and_execute_schedules()
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("Error in scheduler loop")

            await asyncio.sleep(self._check_interval)

    async def _check_and_execute_schedules(self) -> None:
        """Check for due schedules and execute them."""
        from actions.server._database import datetime_to_str
        from actions.server._models import Schedule, get_db

        now = datetime.now(timezone.utc)
        now_str = datetime_to_str(now)

        db = get_db()
        with db.connect():
            # Find all enabled schedules where next_run_at <= now
            schedules = db.select(
                Schedule,
                """
                SELECT * FROM schedule
                WHERE enabled = TRUE
                  AND next_run_at IS NOT NULL
                  AND next_run_at <= ?
                ORDER BY priority DESC, next_run_at ASC
                """,
                [now_str],
            )

        for schedule in schedules:
            try:
                await self._process_schedule(schedule, now)
            except Exception:
                log.exception(
                    f"Error processing schedule {schedule.id} ({schedule.name})"
                )

    async def _process_schedule(self, schedule: "Schedule", now: datetime) -> None:
        """Claim a schedule across PostgreSQL Runtime processes before processing it."""
        from actions.server._database import datetime_to_str
        from actions.server._models import Schedule, get_db

        db = get_db()
        if db.backend_name != "postgresql":
            await self._process_schedule_claimed(schedule, now)
            return

        with db.try_claim_schedule(schedule.id) as claim:
            if not claim:
                return
            claim.ensure_alive()

            with db.connect():
                try:
                    schedule = db.first(
                        Schedule,
                        """
                        SELECT * FROM schedule
                        WHERE id = ?
                          AND enabled = TRUE
                          AND next_run_at IS NOT NULL
                          AND next_run_at <= ?
                        """,
                        [schedule.id, datetime_to_str(now)],
                    )
                except KeyError:
                    return

            process_task = asyncio.create_task(
                self._process_schedule_claimed(schedule, now, claim)
            )
            claim_lost_task = asyncio.create_task(claim.wait_lost())
            done, pending = await asyncio.wait(
                (process_task, claim_lost_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if claim_lost_task in done:
                process_task.cancel()
                await asyncio.gather(process_task, return_exceptions=True)
                raise RuntimeError("PostgreSQL schedule claim was lost")
            await process_task

    async def _process_schedule_claimed(
        self, schedule: Any, now: datetime, claim: Any = None
    ) -> None:
        """
        Process a single schedule - check constraints and execute if allowed.

        Args:
            schedule: The schedule to process
            now: Current time
        """
        # Import here to avoid circular imports
        from actions.server._gen_ids import gen_uuid
        from actions.server._models import ScheduleSkipReason

        schedule_id = schedule.id
        if claim is not None:
            claim.ensure_alive()

        # Check global concurrent limit
        if self._global_running_count >= self._max_concurrent_global:
            log.debug(f"Schedule {schedule_id}: skipped - global limit reached")
            return

        # Check concurrent execution limit for this schedule
        if not await self._check_concurrent_limit(schedule):
            await self._record_skip(
                schedule, now, ScheduleSkipReason.PREVIOUS_RUNNING, claim
            )
            return

        # Check rate limits
        if not await self._check_rate_limit(schedule, now):
            await self._record_skip(
                schedule, now, ScheduleSkipReason.RATE_LIMITED, claim
            )
            return

        # Check dependencies
        if not await self._check_dependencies(schedule):
            await self._record_skip(
                schedule, now, ScheduleSkipReason.DEPENDENCY_FAILED, claim
            )
            return

        # All checks passed - execute the schedule
        if claim is not None:
            claim.ensure_alive()
        execution_id = gen_uuid("schedule_execution")
        await self._execute_schedule(schedule, execution_id, now, claim, automatic=True)

    async def _check_concurrent_limit(self, schedule: "Schedule") -> bool:
        """Check if the schedule's concurrent execution limit allows execution."""
        async with self._lock:
            current_count = len(self._running_executions.get(schedule.id, set()))
            if current_count >= schedule.max_concurrent:
                if schedule.skip_if_running:
                    log.debug(
                        f"Schedule {schedule.id}: concurrent limit reached "
                        f"({current_count}/{schedule.max_concurrent})"
                    )
                    return False
            return True

    async def _check_rate_limit(self, schedule: "Schedule", now: datetime) -> bool:
        """Check if the schedule's rate limits allow execution."""
        if not schedule.rate_limit_enabled:
            return True

        # Clean up old entries
        hour_ago = now - timedelta(hours=1)
        day_ago = now - timedelta(days=1)

        timestamps = self._rate_limit_tracker[schedule.id]
        self._rate_limit_tracker[schedule.id] = [
            ts for ts in timestamps if ts > day_ago
        ]
        timestamps = self._rate_limit_tracker[schedule.id]

        # Check hourly limit
        if schedule.rate_limit_max_per_hour:
            hourly_count = sum(1 for ts in timestamps if ts > hour_ago)
            if hourly_count >= schedule.rate_limit_max_per_hour:
                log.debug(
                    f"Schedule {schedule.id}: hourly rate limit reached "
                    f"({hourly_count}/{schedule.rate_limit_max_per_hour})"
                )
                return False

        # Check daily limit
        if schedule.rate_limit_max_per_day:
            daily_count = len(timestamps)
            if daily_count >= schedule.rate_limit_max_per_day:
                log.debug(
                    f"Schedule {schedule.id}: daily rate limit reached "
                    f"({daily_count}/{schedule.rate_limit_max_per_day})"
                )
                return False

        return True

    async def _check_dependencies(self, schedule: "Schedule") -> bool:
        """Check if the schedule's dependency requirements are met."""
        if not schedule.depends_on_schedule_id:
            return True

        from actions.server._models import (
            ScheduleExecution,
            ScheduleExecutionStatus,
            get_db,
        )

        db = get_db()
        with db.connect():
            # Get the most recent execution of the dependency
            executions = db.select(
                ScheduleExecution,
                """
                SELECT * FROM schedule_execution
                WHERE schedule_id = ?
                ORDER BY actual_start_time DESC
                LIMIT 1
                """,
                [schedule.depends_on_schedule_id],
            )

        if not executions:
            log.debug(
                f"Schedule {schedule.id}: dependency {schedule.depends_on_schedule_id} "
                "has no executions yet"
            )
            return False

        last_execution = executions[0]

        if schedule.dependency_mode == "after_success":
            if last_execution.status != ScheduleExecutionStatus.COMPLETED:
                log.debug(
                    f"Schedule {schedule.id}: dependency not completed "
                    f"(status={last_execution.status})"
                )
                return False
        elif schedule.dependency_mode == "after_any":
            # Any completion status is fine
            if last_execution.status not in (
                ScheduleExecutionStatus.COMPLETED,
                ScheduleExecutionStatus.FAILED,
            ):
                log.debug(
                    f"Schedule {schedule.id}: dependency still running "
                    f"(status={last_execution.status})"
                )
                return False

        return True

    def _take_due_slot(
        self, schedule: "Schedule", now: datetime, *, skipped: bool
    ) -> bool:
        """Consume the exact observed slot in the same transaction as its receipt."""
        from actions.server._database import datetime_to_str
        from actions.server._models import get_db

        next_run = self.compute_next_run(schedule, now)
        stamp = datetime_to_str(now)
        db = get_db()
        with db.cursor() as cursor:
            db.execute_update_returning(
                cursor,
                "UPDATE schedule SET next_run_at=?, enabled=?, updated_at=?, "
                "last_run_at=CASE WHEN ? OR last_run_at > ? THEN last_run_at ELSE ? END "
                "WHERE id=? AND enabled=TRUE AND updated_at=? "
                "AND next_run_at=? AND next_run_at<=? RETURNING id",
                [
                    datetime_to_str(next_run) if next_run else None,
                    schedule.schedule_type != ScheduleType.ONCE,
                    stamp,
                    skipped,
                    stamp,
                    stamp,
                    schedule.id,
                    schedule.updated_at,
                    schedule.next_run_at,
                    stamp,
                ],
            )
            return bool(cursor.fetchall())

    async def _record_skip(
        self,
        schedule: "Schedule",
        now: datetime,
        reason: str,
        claim: Any = None,
    ) -> None:
        """Record a skipped execution."""
        from actions.server._database import datetime_to_str
        from actions.server._gen_ids import gen_uuid
        from actions.server._models import (
            ScheduleExecution,
            ScheduleExecutionStatus,
            get_db,
        )

        execution_id = gen_uuid("schedule_execution")
        db = get_db()
        if claim is not None:
            claim.ensure_alive()

        with db.connect():
            with db.transaction():
                if not self._take_due_slot(schedule, now, skipped=True):
                    return
                execution = ScheduleExecution(
                    id=execution_id,
                    schedule_id=schedule.id,
                    run_id=None,
                    work_item_id=None,
                    scheduled_time=schedule.next_run_at or datetime_to_str(now),
                    actual_start_time=datetime_to_str(now),
                    actual_end_time=datetime_to_str(now),
                    duration_ms=0,
                    status=ScheduleExecutionStatus.SKIPPED,
                    skip_reason=reason,
                )
                db.insert(execution)

        log.info(f"Schedule {schedule.id} ({schedule.name}) skipped: {reason}")

    async def _execute_schedule(
        self,
        schedule: "Schedule",
        execution_id: str,
        now: datetime,
        claim: Any = None,
        *,
        automatic: bool = False,
    ) -> None:
        """Execute a schedule with retry support."""
        from actions.server._database import datetime_to_str
        from actions.server._models import (
            ScheduleExecution,
            ScheduleExecutionStatus,
            get_db,
        )

        # Track this execution
        async with self._lock:
            self._running_executions[schedule.id].add(execution_id)
            self._global_running_count += 1
            self._rate_limit_tracker[schedule.id].append(now)

        db = get_db()

        try:
            if claim is not None:
                claim.ensure_alive()
            # Create initial execution record
            with db.connect():
                with db.transaction():
                    if automatic:
                        if not self._take_due_slot(schedule, now, skipped=False):
                            return
                    else:
                        # Manual intervention does not move a recurring schedule.
                        stamp = datetime_to_str(now)
                        db.execute(
                            "UPDATE schedule SET last_run_at=?, updated_at=?, "
                            "enabled=CASE WHEN schedule_type='once' THEN FALSE ELSE enabled END, "
                            "next_run_at=CASE WHEN schedule_type='once' THEN NULL ELSE next_run_at END "
                            "WHERE id=? AND (last_run_at IS NULL OR last_run_at<=?)",
                            [stamp, stamp, schedule.id, stamp],
                        )
                    execution = ScheduleExecution(
                        id=execution_id,
                        schedule_id=schedule.id,
                        run_id=None,
                        work_item_id=None,
                        scheduled_time=(schedule.next_run_at if automatic else None)
                        or datetime_to_str(now),
                        actual_start_time=datetime_to_str(now),
                        actual_end_time=None,
                        duration_ms=None,
                        status=ScheduleExecutionStatus.RUNNING,
                        attempt_number=1,
                    )
                    db.insert(execution)

            # Execute with retry logic
            outcome = await self._execute_with_retry(schedule, execution_id, claim)
            error = outcome.error
            success = error is None

            # Update execution record
            if claim is not None:
                claim.ensure_alive()
            end_time = datetime.now(timezone.utc)
            duration_ms = int((end_time - now).total_seconds() * 1000)

            with db.connect():
                with db.transaction():
                    update_fields: Dict[str, Any] = {
                        "actual_end_time": datetime_to_str(end_time),
                        "duration_ms": duration_ms,
                        "status": (
                            ScheduleExecutionStatus.COMPLETED
                            if success
                            else ScheduleExecutionStatus.FAILED
                        ),
                    }

                    links = {
                        name: value
                        for name, value in (
                            ("run_id", outcome.run_id),
                            ("work_item_id", outcome.work_item_id),
                        )
                        if value is not None
                    }
                    if links:
                        update_fields.update(links)
                        update_fields["result_json"] = json.dumps(links)
                    if error:
                        update_fields["error_message"] = str(error)

                    db.update_by_id(ScheduleExecution, execution_id, update_fields)

                    execution = db.first(
                        ScheduleExecution,
                        "SELECT * FROM schedule_execution WHERE id = ?",
                        [execution_id],
                    )

            await self._send_notifications(schedule, execution, success, error)

            log.info(
                f"Schedule {schedule.id} ({schedule.name}) "
                f"{'completed' if success else 'failed'} "
                f"(duration={duration_ms}ms)"
            )

        finally:
            # Clean up tracking
            async with self._lock:
                self._running_executions[schedule.id].discard(execution_id)
                self._global_running_count -= 1

    async def _execute_with_retry(
        self,
        schedule: "Schedule",
        execution_id: str,
        claim: Any = None,
    ) -> _DispatchOutcome:
        """Retry pre-dispatch errors only. A submitted operation owns its outcome."""
        from actions.server._models import (
            ScheduleExecution,
            ScheduleExecutionStatus,
            get_db,
        )

        max_attempts = 1
        if schedule.retry_enabled:
            max_attempts = schedule.retry_max_attempts

        last_error = None
        for attempt in range(1, max_attempts + 1):
            try:
                if claim is not None:
                    claim.ensure_alive()
                # Update attempt number
                if attempt > 1:
                    db = get_db()
                    with db.connect():
                        with db.transaction():
                            db.update_by_id(
                                ScheduleExecution,
                                execution_id,
                                {
                                    "attempt_number": attempt,
                                    "status": ScheduleExecutionStatus.RETRYING,
                                },
                            )

                # Execute the action
                return await self._trigger_action(schedule, execution_id, claim)

            except Exception as e:
                last_error = str(e)
                log.warning(
                    f"Schedule {schedule.id} attempt {attempt}/{max_attempts} failed: {e}"
                )

                if attempt < max_attempts and schedule.retry_enabled:
                    # Calculate delay with exponential backoff
                    delay = schedule.retry_delay_seconds * (
                        schedule.retry_backoff_multiplier ** (attempt - 1)
                    )
                    log.info(f"Retrying schedule {schedule.id} in {delay}s...")
                    await asyncio.sleep(delay)

        return _DispatchOutcome(error=last_error or "Schedule could not be started")

    async def _trigger_action(
        self, schedule: "Schedule", execution_id: str, claim: Any = None
    ) -> _DispatchOutcome:
        if schedule.execution_mode == "run":
            return await self._create_action_run(schedule, execution_id, claim)
        if schedule.execution_mode == "work_item":
            return await self._create_work_item(schedule, claim)
        raise ValueError(f"Unknown execution mode: {schedule.execution_mode}")

    async def _create_action_run(
        self, schedule: "Schedule", execution_id: str, claim: Any = None
    ) -> _DispatchOutcome:
        """Link the admitted Run before waiting for its outcome."""
        from actions.server._actions_run import (
            _create_run,
            _create_run_artifacts_dir,
            execute_action_for_scheduler,
        )
        from actions.server._gen_ids import gen_uuid
        from actions.server._models import (
            Action,
            ActionPackage,
            ScheduleExecution,
            get_db,
        )

        if not schedule.action_id:
            raise ValueError("Schedule has no action_id configured")

        db = get_db()
        with db.connect():
            try:
                action = db.first(
                    Action,
                    "SELECT * FROM action WHERE id = ?",
                    [schedule.action_id],
                )
            except KeyError:
                raise ValueError(f"Action not found: {schedule.action_id}")

            if not action.enabled:
                raise ValueError(f"Action {action.id} is disabled")

            # Get the action package
            try:
                action_package = db.first(
                    ActionPackage,
                    "SELECT * FROM action_package WHERE id = ?",
                    [action.action_package_id],
                )
            except KeyError:
                raise ValueError(
                    f"Action package not found: {action.action_package_id}"
                )

        # Parse inputs
        inputs = json.loads(schedule.inputs_json) if schedule.inputs_json else {}

        # Create the run
        if claim is not None:
            claim.ensure_alive()
        run_id = gen_uuid("run")
        relative_artifacts_dir = _create_run_artifacts_dir(action, run_id)

        try:
            with db.connect():
                _create_run(
                    action=action,
                    run_id=run_id,
                    inputs=inputs,
                    relative_artifacts_dir=relative_artifacts_dir,
                    request_id=f"schedule:{schedule.id}",
                    schedule_execution_id=execution_id,
                )
        except Exception:
            # Artifact binding and cache notification happen after commit.
            log.exception("Could not confirm admission for Schedule %s", schedule.id)
            with db.connect():
                recorded = db.first(
                    ScheduleExecution,
                    "SELECT * FROM schedule_execution WHERE id=?",
                    [execution_id],
                )
            return _DispatchOutcome(
                run_id=recorded.run_id,
                error="Run admission unconfirmed. Inspect Run History before retrying.",
            )

        log.info(
            f"Schedule {schedule.id}: executing run {run_id} for action {action.name}"
        )

        # Actually execute the action
        try:
            if claim is not None:
                claim.ensure_alive()
            success, _ = await execute_action_for_scheduler(
                action=action,
                action_package=action_package,
                run_id=run_id,
                inputs=inputs,
                relative_artifacts_dir=relative_artifacts_dir,
            )
        except Exception:
            log.exception("Schedule %s could not confirm Run %s", schedule.id, run_id)
            return _DispatchOutcome(
                run_id=run_id,
                error="Run outcome unconfirmed. Inspect the Run before retrying.",
            )
        return _DispatchOutcome(
            run_id=run_id,
            error=None if success else "Run did not succeed. Inspect the linked Run.",
        )

    async def _create_work_item(
        self, schedule: "Schedule", claim: Any = None
    ) -> _DispatchOutcome:
        """
        Create a work item for a schedule.

        Uses the actions-work-items package to create work items that can be
        consumed by producer-consumer workflows.

        Report a failed submission when no Work Item ID was confirmed.
        """
        inputs = json.loads(schedule.inputs_json) if schedule.inputs_json else {}
        queue_name = schedule.work_item_queue or "default"

        # Add schedule metadata
        inputs["_schedule_id"] = schedule.id
        inputs["_schedule_name"] = schedule.name
        inputs["_scheduled_at"] = datetime.now(timezone.utc).isoformat()

        try:
            if claim is not None:
                claim.ensure_alive()
            from actions.server._settings import get_settings
            from actions.server._work_items_import import load_work_items_types

            # Create adapter targeting the action server's work items storage
            settings = get_settings()

            # Use action server's data directory for work items
            db_path = str(settings.datadir / "workitems.db")
            files_dir = str(settings.datadir / "work_item_files")

            SQLiteAdapter, _ = load_work_items_types()
            adapter = SQLiteAdapter(
                db_path=db_path,
                queue_name=queue_name,
                files_dir=files_dir,
            )
            work_item_id = adapter.seed_input(payload=inputs, queue_name=queue_name)

            if not work_item_id:
                raise RuntimeError("No Work Item ID received")
            return _DispatchOutcome(work_item_id=work_item_id)
        except Exception:
            log.exception(
                "Schedule %s could not confirm Work Item creation", schedule.id
            )
            return _DispatchOutcome(
                error="Work Item creation unconfirmed. Inspect the queue before retrying."
            )

    async def _send_notifications(
        self,
        schedule: "Schedule",
        execution: "ScheduleExecution",
        success: bool,
        error: Optional[str],
    ) -> None:
        """Send notifications based on schedule configuration."""
        should_notify = (success and schedule.notify_on_success) or (
            not success and schedule.notify_on_failure
        )

        if not should_notify:
            return

        notification_error = None

        # Webhook notification
        if schedule.notification_webhook_url:
            try:
                await self._send_webhook_notification(
                    schedule, execution, success, error
                )
            except Exception as e:
                notification_error = f"Webhook failed: {e}"
                log.exception(f"Failed to send webhook notification: {e}")

        # Email notification
        if schedule.notification_email:
            try:
                await self._send_email_notification(schedule, execution, success, error)
            except Exception as e:
                if notification_error:
                    notification_error += f"; Email failed: {e}"
                else:
                    notification_error = f"Email failed: {e}"
                log.exception(f"Failed to send email notification: {e}")

        # Update notification status
        if schedule.notification_webhook_url or schedule.notification_email:
            from actions.server._models import ScheduleExecution, get_db

            db = get_db()
            with db.connect():
                with db.transaction():
                    db.update_by_id(
                        ScheduleExecution,
                        execution.id,
                        {
                            "notification_sent": notification_error is None,
                            "notification_error": notification_error,
                        },
                    )

    async def _send_webhook_notification(
        self,
        schedule: "Schedule",
        execution: "ScheduleExecution",
        success: bool,
        error: Optional[str],
    ) -> None:
        """Send a webhook notification."""
        import aiohttp

        assert schedule.notification_webhook_url is not None

        payload = {
            "schedule_id": schedule.id,
            "schedule_name": schedule.name,
            "execution_id": execution.id,
            "success": success,
            "status": "completed" if success else "failed",
            "error": error,
            "scheduled_time": execution.scheduled_time,
            "actual_start_time": execution.actual_start_time,
            "duration_ms": execution.duration_ms,
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(
                schedule.notification_webhook_url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status >= 400:
                    raise Exception(f"Webhook returned status {response.status}")

        log.info(f"Sent webhook notification for schedule {schedule.id}")

    async def _send_email_notification(
        self,
        schedule: "Schedule",
        execution: "ScheduleExecution",
        success: bool,
        error: Optional[str],
    ) -> None:
        """Send an email notification."""
        # Email notification requires SMTP configuration
        # This is handled by the NotificationService
        from actions.server._notifications import get_notification_service

        service = get_notification_service()
        if service is None:
            log.warning("Email notifications not configured (no SMTP settings)")
            return
        assert schedule.notification_email is not None

        subject = (
            f"[{'SUCCESS' if success else 'FAILURE'}] " f"Schedule: {schedule.name}"
        )

        body = f"""
Schedule Execution Report
========================

Schedule: {schedule.name}
Status: {'Completed successfully' if success else 'Failed'}
Execution ID: {execution.id}
Scheduled Time: {execution.scheduled_time}
Start Time: {execution.actual_start_time}
Duration: {execution.duration_ms}ms
"""

        if error:
            body += f"\nError:\n{error}\n"

        await service.send_email(
            to=schedule.notification_email,
            subject=subject,
            body=body,
        )

        log.info(f"Sent email notification for schedule {schedule.id}")

    def compute_next_run(
        self,
        schedule: "Schedule",
        after: Optional[datetime] = None,
    ) -> Optional[datetime]:
        """
        Compute the next run time for a schedule.

        Args:
            schedule: The schedule to compute next run for
            after: Base time for calculation (defaults to now)

        Returns:
            Next run time in UTC, or None if no more runs
        """
        if after is None:
            after = datetime.now(timezone.utc)

        schedule_type = schedule.schedule_type

        if schedule_type == ScheduleType.CRON:
            assert schedule.cron_expression is not None
            return self._compute_cron_next(
                schedule.cron_expression,
                schedule.timezone,
                after,
            )
        elif schedule_type == ScheduleType.INTERVAL:
            assert schedule.interval_seconds is not None
            return self._compute_interval_next(
                schedule.interval_seconds,
                after,
            )
        elif schedule_type == ScheduleType.WEEKDAY:
            assert schedule.weekday_config_json is not None
            return self._compute_weekday_next(
                schedule.weekday_config_json,
                schedule.timezone,
                after,
            )
        elif schedule_type == ScheduleType.ONCE:
            try:
                once = once_in_utc(schedule.once_at, schedule.timezone)
            except ValueError:
                # A legacy invalid entry must not block startup of other schedules.
                log.warning("Cannot resolve one-time schedule %s", schedule.id)
                return None
            return once if once > after else None
        else:
            log.warning(f"Unknown schedule type: {schedule_type}")
            return None

    def _compute_cron_next(
        self,
        cron_expression: str,
        timezone_str: str,
        after: datetime,
    ) -> datetime:
        """Compute next run time from cron expression."""
        croniter = _get_croniter()

        try:
            import pytz

            tz = pytz.timezone(timezone_str)
        except ImportError:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(timezone_str)

        # Convert to local timezone for cron calculation
        if after.tzinfo is None:
            after = after.replace(tzinfo=timezone.utc)
        local_after = after.astimezone(tz)

        cron = croniter(cron_expression, local_after)
        next_local = cron.get_next(datetime)

        # Convert back to UTC
        if hasattr(next_local, "astimezone"):
            return next_local.astimezone(timezone.utc)
        else:
            # Handle naive datetime
            return next_local.replace(tzinfo=timezone.utc)

    def _compute_interval_next(
        self,
        interval_seconds: int,
        after: datetime,
    ) -> datetime:
        """Compute next run time for interval-based schedule."""
        return after + timedelta(seconds=interval_seconds)

    def _compute_weekday_next(
        self,
        weekday_config_json: str,
        timezone_str: str,
        after: datetime,
    ) -> datetime:
        """Compute next run time for weekday-based schedule."""
        config = json.loads(weekday_config_json)
        days = config.get("days", [])  # 0=Monday, 6=Sunday
        time_str = config.get("time", "09:00")  # HH:MM format

        if not days:
            raise ValueError("Weekday schedule has no days configured")

        try:
            import pytz

            tz = pytz.timezone(timezone_str)
        except ImportError:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(timezone_str)

        # Parse time
        hour, minute = map(int, time_str.split(":"))

        # Convert after to local time
        if after.tzinfo is None:
            after = after.replace(tzinfo=timezone.utc)
        local_after = after.astimezone(tz)

        # Find next occurrence
        current = local_after.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # If current time is past today's scheduled time, start from tomorrow
        if current <= local_after:
            current += timedelta(days=1)

        # Find the next matching weekday
        for _ in range(8):  # Max 7 days + 1 for edge cases
            if current.weekday() in days:
                break
            current += timedelta(days=1)

        return current.astimezone(timezone.utc)


# Global scheduler instance
_global_scheduler: Optional[SchedulerEngine] = None


def get_scheduler() -> Optional[SchedulerEngine]:
    """Get the global scheduler instance."""
    return _global_scheduler


def set_scheduler(scheduler: Optional[SchedulerEngine]) -> None:
    """Set the global scheduler instance."""
    global _global_scheduler
    _global_scheduler = scheduler


async def initialize_schedule_next_runs() -> None:
    """
    Initialize next_run_at for all enabled schedules that don't have one.

    This should be called on server startup.
    """
    from actions.server._database import datetime_to_str
    from actions.server._models import Schedule, get_db

    scheduler = get_scheduler()
    if scheduler is None:
        return

    db = get_db()
    now = datetime.now(timezone.utc)

    with db.connect():
        # Find schedules without next_run_at
        schedules = db.select(
            Schedule,
            """
            SELECT * FROM schedule
            WHERE enabled = TRUE AND next_run_at IS NULL
            """,
        )

        for schedule in schedules:
            next_run = scheduler.compute_next_run(schedule, now)
            if next_run:
                with db.transaction():
                    db.update_by_id(
                        Schedule,
                        schedule.id,
                        {
                            "next_run_at": datetime_to_str(next_run),
                            "updated_at": datetime_to_str(now),
                        },
                    )
                log.info(
                    f"Initialized next_run_at for schedule {schedule.id}: {next_run}"
                )
