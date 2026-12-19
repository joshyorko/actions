"""
Note: this is easy while we're in a single process!

If we ever change the design to support multiple processes we'd need to have a
way to synchronize state across multiple processes.
"""
import logging
import threading
import typing
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Literal, Optional

if typing.TYPE_CHECKING:
    from ._database import Database
    from ._models import Run, RunSummaryRecord


log = logging.getLogger(__name__)


@dataclass(slots=True)
class RunFieldsMetadata:
    id: str
    status: int
    start_time: str
    numbered_id: int


@dataclass(slots=True)
class RunChangeEvent:
    ev: Literal["added", "changed"]
    run: "Run"
    changes: Optional[dict[str, Any]] = None


class RunRuntimeInfo:
    def __init__(self, run_id: str):
        from actions.server._robo_utils.callback import Callback

        self._run_id = run_id
        self._canceled = False
        self.on_cancel = Callback()

    def cancel(self):
        self._canceled = True

        if not len(self.on_cancel):
            log.info(
                f"No listeners registered during run {self._run_id} cancellation (this means that it is still in the not run state)."
            )

        self.on_cancel()  # Notify all listeners that the run was canceled.

    def is_canceled(self) -> bool:
        return self._canceled


class LegacyRobotUnavailable(RuntimeError):
    """The local Robot launch bound has been reached or shutdown has begun."""

    def __init__(self, *, shutting_down: bool) -> None:
        self.shutting_down = shutting_down
        super().__init__(
            "Runtime stopping" if shutting_down else "Robot capacity exhausted"
        )


class LegacyRobotPackageBusy(RuntimeError):
    """A keyed launch needs an independent package output directory."""


class LegacyRobotInfo(RunRuntimeInfo):
    """Order an accepted cancellation against each preparation and task spawn."""

    def __init__(self, run_id: str):
        super().__init__(run_id)
        self._launch_lock = threading.Lock()
        self.launch_count = 0
        self.package_root: str | None = None
        self.keyed = False

    @property
    def cancelled(self) -> bool:
        return self.is_canceled()

    @contextmanager
    def launch_guard(self):
        with self._launch_lock:
            if self.cancelled:
                raise InterruptedError("Robot launch cancelled")
            yield
            self.launch_count += 1

    def cancel(self):
        with self._launch_lock:
            if not self.cancelled:
                super().cancel()


class RunsState:
    def __init__(self, db: "Database"):
        # Clients that want to register/unregister must use this semaphore
        # to avoid racing conditions.
        #
        # This is done because the expected scenario is the following:
        # 1. The client acquires this semaphore
        # 2. then notifies about existing
        # 3. then registers so that it knows about new runs in the structure
        #
        # In this case, if the client doesn't hold the semaphore himself we
        # could have a racing condition.
        #
        # We could make it an RLock, but then we'd need a wrapper to do the
        # verification on whether it's acquired, so, we use a Semaphore to
        # use the `_value` to do the needed asserts.
        self.semaphore = threading.Semaphore(1)

        # Use dict keys for uniqueness and ordering.
        self._run_listeners: Dict[Any, int] = {}

        self._db = db
        self._run_id_to_runtime_info: dict[str, RunRuntimeInfo] = {}
        self._robots_stopping = False
        # Serialize only keyed lookup and admission, never RCC execution.
        self.robot_dispatch_lock = threading.Lock()

    def robot_dispatch_receipt(self, run_id: str) -> tuple[str, int, bool] | None:
        """Read the small durable receipt and the local worker's ownership together."""
        with self.semaphore, self._db.connect(), self._db.cursor() as cursor:
            self._db.execute_query(
                cursor,
                "SELECT request_id, status FROM run WHERE id=? AND run_type='robot' "
                "AND NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)",
                [run_id],
            )
            row = cursor.fetchone()
            if row is None:
                return None
            owned = isinstance(
                self._run_id_to_runtime_info.get(run_id), LegacyRobotInfo
            )
            return row[0], row[1], owned

    @contextmanager
    def admit_legacy_robot(
        self,
        run_id: str,
        limit: int,
        *,
        package_root: str | None = None,
        keyed: bool = False,
    ):
        """Reserve an existing Run slot until rollback or terminal commit."""
        info = LegacyRobotInfo(run_id)
        info.package_root = package_root
        info.keyed = keyed
        with self.semaphore:
            if (
                self._robots_stopping
                or sum(
                    isinstance(entry, LegacyRobotInfo)
                    for entry in self._run_id_to_runtime_info.values()
                )
                >= limit
            ):
                raise LegacyRobotUnavailable(shutting_down=self._robots_stopping)
            if package_root is not None and any(
                isinstance(other, LegacyRobotInfo)
                and (keyed or other.keyed)
                and other.package_root == package_root
                for other in self._run_id_to_runtime_info.values()
            ):
                raise LegacyRobotPackageBusy(
                    "Use a separate package directory for each active Robot."
                )
            if run_id in self._run_id_to_runtime_info or self.is_scoped_run(run_id):
                raise RuntimeError("Run identity is already in use")
            self._run_id_to_runtime_info[run_id] = info
        try:
            yield info
        except BaseException:
            with self.semaphore:
                if self._run_id_to_runtime_info.get(run_id) is info:
                    del self._run_id_to_runtime_info[run_id]
            raise

    def stop_legacy_robots(self) -> None:
        """Close admission before the server waits for background callbacks."""
        with self.semaphore:
            self._robots_stopping = True
            for info in self._run_id_to_runtime_info.values():
                if isinstance(info, LegacyRobotInfo):
                    info.cancel()

    def get_current_run_state(
        self, offset: int = 0, limit: int = 200, run_type: Optional[str] = None
    ) -> list["Run"]:
        from ._database import Database
        from ._models import Run

        assert (
            self.semaphore._value == 0
        ), "Clients getting the current run state must acquire the semaphore."
        db: Database = self._db

        with db.connect():
            query = "SELECT * FROM run WHERE NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)"
            values: list[Any] = []
            if run_type:
                query += " AND run_type = ?"
                values.append(run_type)
            query += " ORDER BY numbered_id DESC LIMIT ? OFFSET ?"
            values.extend((limit, offset))
            return db.select(Run, query, values)

    def get_current_run_summaries(
        self,
        offset: int = 0,
        limit: int = 200,
        run_type: Optional[str] = None,
        *,
        search: Optional[str] = None,
        day: Optional[date] = None,
        status: Optional[str] = None,
        action: Optional[str] = None,
        package: Optional[str] = None,
    ) -> list["RunSummaryRecord"]:
        from ._database import Database
        from ._models import RunSummaryRecord

        assert (
            self.semaphore._value == 0
        ), "Clients getting the current run state must acquire the semaphore."
        db: Database = self._db

        with db.connect():
            if not any((search, day, status)) and action is None and package is None:
                query = (
                    "SELECT id, status, action_id, start_time, run_time, numbered_id, "
                    "run_type, robot_package_path, robot_task_name FROM run "
                    "WHERE NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)"
                )
                values: list[Any] = []
                if run_type:
                    query += " AND run_type = ?"
                    values.append(run_type)
                query += " ORDER BY numbered_id DESC LIMIT ? OFFSET ?"
                values.extend((limit, offset))
                return db.select(RunSummaryRecord, query, values)
            query = (
                "SELECT r.id, r.status, r.action_id, r.start_time, r.run_time, "
                "r.numbered_id, r.run_type, r.robot_package_path, r.robot_task_name FROM run r "
                "LEFT JOIN action a ON a.id=r.action_id "
                "LEFT JOIN action_package p ON p.id=a.action_package_id "
                "WHERE NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=r.id)"
            )
            values = []
            if run_type:
                query += " AND r.run_type = ?"
                values.append(run_type)
            if search and search.strip():
                term = (
                    search.strip()
                    .lower()
                    .replace("!", "!!")
                    .replace("%", "!%")
                    .replace("_", "!_")
                )
                columns = (
                    "r.id",
                    "r.action_id",
                    "r.robot_task_name",
                    "r.robot_package_path",
                    "a.name",
                    "p.name",
                )
                query += (
                    " AND ("
                    + " OR ".join(
                        f"LOWER(COALESCE({column}, '')) LIKE ? ESCAPE '!'"
                        for column in columns
                    )
                    + ")"
                )
                values.extend([f"%{term}%"] * 6)
            if day:
                expression = (
                    "(r.start_time::timestamptz AT TIME ZONE 'UTC')::date"
                    if db.backend_name == "postgresql"
                    else "date(r.start_time)"
                )
                query += f" AND {expression} = ?"
                values.append(day.isoformat())
            if status:
                query += " AND r.status = ?"
                values.append(
                    {
                        "not_run": 0,
                        "running": 1,
                        "passed": 2,
                        "failed": 3,
                        "cancelled": 4,
                    }[status]
                )
            if action is not None:
                query += " AND a.name = ?"
                values.append(action)
            if package is not None:
                query += " AND p.name = ?"
                values.append(package)
            query += " ORDER BY r.numbered_id DESC LIMIT ? OFFSET ?"
            values.extend((limit, offset))
            return db.select(RunSummaryRecord, query, values)

    def get_run_fields_metadata(self, run_id: str) -> RunFieldsMetadata:
        """Project the fields used by the Run inspection header from the database."""
        assert run_id, "Run id cannot be empty."
        assert self.semaphore._value == 0, "Clients must acquire the semaphore."
        with self._db.connect():
            return self._db.first(
                RunFieldsMetadata,
                "SELECT id, status, start_time, numbered_id FROM run "
                "WHERE id = ? AND NOT EXISTS "
                "(SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)",
                [run_id],
            )

    def get_run_from_id(self, run_id: str) -> "Run":
        """
        Returns the run associated with the run id (or throws a KeyError if not found).
        """
        assert run_id, "Run id cannot be empty."
        from ._database import Database
        from ._models import Run

        assert (
            self.semaphore._value == 0
        ), "Clients getting the current run state must acquire the semaphore."
        db: Database = self._db

        with db.connect():
            return db.first(
                Run,
                "SELECT * FROM run WHERE id = ? AND NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)",
                [run_id],
            )

    def get_run_from_request_id(self, request_id: str) -> "Run":
        """
        Returns the run associated with the request id (or throws a KeyError if not found).
        """
        assert request_id, "Request id cannot be empty."
        from ._database import Database
        from ._models import Run

        assert (
            self.semaphore._value == 0
        ), "Clients getting the current run state must acquire the semaphore."
        db: Database = self._db

        with db.connect():
            return db.first(
                Run,
                "SELECT * FROM run WHERE request_id = ? AND NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)",
                [request_id],
            )

    def is_scoped_run(self, run_id: str) -> bool:
        """Known scoped Runs never enter unauthenticated legacy read/cache paths."""
        from .run_outputs.models import RunPin

        with self._db.connect():
            return bool(self._db.all(RunPin, where="run_id=?", values=[run_id]))

    def register(self, listener):
        assert (
            self.semaphore._value == 0
        ), "Clients registering must acquire the semaphore."
        self._run_listeners[listener] = 1

    def unregister(self, listener):
        assert (
            self.semaphore._value == 0
        ), "Clients unregistering must acquire the semaphore."
        self._run_listeners.pop(listener, None)

    def on_run_inserted(self, run: "Run"):
        if self.is_scoped_run(run.id):
            return
        # Keep a stable shallow snapshot without copying potentially large payloads.
        run_copy = copy(run)
        with self.semaphore:
            for listener in self._run_listeners.keys():
                listener(RunChangeEvent("added", run_copy))

    def create_run_runtime_info(self, run_id: str) -> RunRuntimeInfo:
        """
        Creates the runtime info for a run and returns it.
        """
        if self.is_scoped_run(run_id):
            raise PermissionError("scoped Run requires common authorized lifecycle")
        runtime_info = RunRuntimeInfo(run_id)
        assert run_id not in self._run_id_to_runtime_info
        self._run_id_to_runtime_info[run_id] = runtime_info
        return runtime_info

    def discard_run_runtime_info(
        self, run_id: str, runtime_info: RunRuntimeInfo
    ) -> bool:
        """Retire only the cancellation state owned by this completed dispatch."""
        with self.semaphore:
            if self._run_id_to_runtime_info.get(run_id) is not runtime_info:
                return False
            del self._run_id_to_runtime_info[run_id]
            return True

    def on_run_changed(self, run: "Run", changes: Dict[str, Any]):
        from actions.server._models import RunStatus

        if self.is_scoped_run(run.id):
            return

        # Keep a stable shallow snapshot without copying potentially large payloads.
        run_copy = copy(run)
        changes_copy = changes.copy()
        with self.semaphore:
            for listener in self._run_listeners.keys():
                listener(RunChangeEvent("changed", run_copy, changes_copy))

            if run_copy.status not in (RunStatus.RUNNING, RunStatus.NOT_RUN):
                # Finished run, remove from runtime info.
                self._run_id_to_runtime_info.pop(run_copy.id, None)

    @contextmanager
    def legacy_terminal_commit(self, run_id: str, runtime_info: RunRuntimeInfo):
        """Order a legacy terminal write against cancellation admission."""
        with self.semaphore:
            if self._run_id_to_runtime_info.get(run_id) is not runtime_info:
                raise RuntimeError("Legacy run no longer owns its runtime state")
            yield runtime_info.is_canceled()
            self._run_id_to_runtime_info.pop(run_id, None)

    def cancel_run(self, run_id: str) -> bool:
        """
        Cancels a run.

        Args:
            run_id: The ID of the run to cancel.

        Returns:
            True if the run was canceled, False otherwise (if the run was not running).
        """

        if self.is_scoped_run(run_id):
            return False
        with self.semaphore:
            runtime_info = self._run_id_to_runtime_info.get(run_id)
            if runtime_info is not None:
                log.info(f"Cancelling run {run_id}.")
                runtime_info.cancel()
                return True
            log.info(f"Unable to cancel run {run_id} (no runtime info found).")
            return False


_runs_state: Optional[RunsState] = None


@contextmanager
def use_runs_state_ctx(db: "Database"):
    global _runs_state
    _runs_state = RunsState(db)
    try:
        yield _runs_state
    finally:
        _runs_state.stop_legacy_robots()
        _runs_state = None


def get_global_runs_state() -> RunsState:
    assert _runs_state
    return _runs_state
