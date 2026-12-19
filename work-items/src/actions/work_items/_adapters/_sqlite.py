"""SQLite adapter for work item storage.

This provides a file-based, cross-platform storage backend for work items
using SQLite. It supports multiple queues, file attachments, and full
work item lifecycle management.
"""

import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .._exceptions import EmptyQueue
from .._fencing import (
    ClaimRejected,
    ReceiptVerifier,
    RetryEvidence,
    WorkItemClaim,
    retry_record,
    validate_lease,
    validate_owner,
    verify_retry,
)
from .._paths import resolve_attachment_path, resolve_item_directory
from .._types import ExceptionType, JSONType, State
from ._base import BaseAdapter

log = logging.getLogger(__name__)

SCHEMA_VERSION = 7
LEGACY_SCHEMA_VERSION = 6


class SQLiteAdapter(BaseAdapter):
    """SQLite-based storage adapter for work items.

    This adapter stores work items in a SQLite database with file
    attachments stored on the filesystem. It supports:
    - Multiple queues
    - FIFO ordering
    - File attachments
    - Full lifecycle tracking
    """

    def __init__(
        self,
        db_path: str | None = None,
        queue_name: str = "default",
        output_queue_name: str | None = None,
        files_dir: str = "./work_item_files",
    ):
        """Initialize the SQLite adapter.

        Args:
            db_path: Path to SQLite database file.
            queue_name: Name of the input queue.
            output_queue_name: Name of the output queue (default: {queue_name}_output).
            files_dir: Directory for file attachments.
        """
        configured_db_path = (
            os.environ["RC_WORKITEM_DB_PATH"]
            if "RC_WORKITEM_DB_PATH" in os.environ
            else "./workitems.db"
        )
        self._db_path = Path(db_path or configured_db_path)
        self._queue_name = queue_name or os.environ.get("RC_WORKITEM_QUEUE_NAME", "default")
        self._output_queue_name = (
            output_queue_name
            or os.environ.get("RC_WORKITEM_OUTPUT_QUEUE_NAME")
            or f"{self._queue_name}_output"
        )
        self._files_dir = Path(
            files_dir or os.environ.get("RC_WORKITEM_FILES_DIR", "./work_item_files")
        )
        self._orphan_timeout_minutes = int(
            os.environ.get("RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES", "30")
        )

        # Ensure directories exist
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._files_dir.mkdir(parents=True, exist_ok=True)

        # Initialize database
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        """Get a database connection."""
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        """Create or transactionally migrate the database to the canonical schema."""
        with self._get_conn() as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                version_table_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
                ).fetchone()
                if version_table_exists:
                    version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
                    if version is not None and version > SCHEMA_VERSION:
                        raise ValueError(
                            f"Database schema version {version} is newer than supported "
                            f"version {SCHEMA_VERSION}"
                        )
                    if version == 7:
                        # Recovery v1 adds side tables to the complete v6 layout.
                        conn.execute("SELECT queue FROM recovery_scope_v1 LIMIT 0")
                        return

                work_items_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'work_items'"
                ).fetchone()
                if work_items_exists:
                    self._migrate_existing_schema(conn)
                else:
                    self._create_schema(conn)

                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_version (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_version(version) VALUES (?)",
                    (LEGACY_SCHEMA_VERSION,),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE work_items (
                    id TEXT PRIMARY KEY,
                    queue_name TEXT NOT NULL,
                    parent_id TEXT,
                    state TEXT NOT NULL DEFAULT 'PENDING',
                    payload TEXT,
                    exception_type TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reserved_at TEXT,
                    released_at TEXT,
                    claim_owner TEXT,
                    claim_epoch INTEGER NOT NULL DEFAULT 0,
                    claim_deadline_ms INTEGER,
                    FOREIGN KEY (parent_id) REFERENCES work_items(id)
                )"""
        )
        conn.execute(
            """CREATE TABLE work_item_files (
                    id TEXT PRIMARY KEY,
                    work_item_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    original_name TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (work_item_id) REFERENCES work_items(id)
                )"""
        )
        conn.execute("CREATE INDEX idx_work_items_queue_state ON work_items(queue_name, state)")
        conn.execute("CREATE INDEX idx_work_items_parent ON work_items(parent_id)")
        conn.execute("CREATE INDEX idx_work_item_files_item ON work_item_files(work_item_id)")
        conn.execute(
            "CREATE UNIQUE INDEX idx_work_item_files_name ON work_item_files(work_item_id, name)"
        )

    def _migrate_existing_schema(self, conn: sqlite3.Connection) -> None:
        """Rebuild either historical layout without exposing a partial migration."""
        item_columns = {row[1] for row in conn.execute("PRAGMA table_info(work_items)")}
        file_table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'work_item_files'"
        ).fetchone()
        file_columns = (
            {row[1] for row in conn.execute("PRAGMA table_info(work_item_files)")}
            if file_table_exists
            else set()
        )
        legacy_file_schema = {"work_item_id", "filename", "filepath", "created_at"}
        current_file_schema = {
            "id",
            "work_item_id",
            "name",
            "original_name",
            "file_path",
            "created_at",
        }
        if file_table_exists and file_columns not in (
            legacy_file_schema,
            current_file_schema,
        ):
            raise ValueError(
                "Unsupported work_item_files schema; refusing migration to avoid metadata loss"
            )

        for index in (
            "idx_work_items_queue_state",
            "idx_work_items_parent",
            "idx_work_item_files_item",
            "idx_work_item_files_name",
            "idx_queue_state",
            "idx_parent",
            "idx_orphan_check",
        ):
            conn.execute(f'DROP INDEX IF EXISTS "{index}"')
        conn.execute("ALTER TABLE work_items RENAME TO work_items_migration_source")
        if file_table_exists:
            conn.execute("ALTER TABLE work_item_files RENAME TO work_item_files_migration_source")
        self._create_schema(conn)

        def column(name: str, fallback: str = "NULL") -> str:
            return f'"{name}"' if name in item_columns else fallback

        state = (
            f"CASE {column('state', repr(State.PENDING.value))} "
            f"WHEN 'RESERVED' THEN '{State.IN_PROGRESS.value}' "
            f"WHEN 'COMPLETED' THEN '{State.DONE.value}' "
            f"ELSE {column('state', repr(State.PENDING.value))} END"
        )
        created_at = (
            f"COALESCE({column('created_at')}, {column('reserved_at')}, "
            f"{column('released_at')}, CURRENT_TIMESTAMP)"
        )
        updated_at = (
            f"COALESCE({column('updated_at')}, {column('released_at')}, "
            f"{column('reserved_at')}, {created_at})"
        )
        conn.execute(
            f"""INSERT INTO work_items (
                id, queue_name, parent_id, state, payload, exception_type, error_code,
                error_message, created_at, updated_at, reserved_at, released_at,
                claim_owner, claim_epoch, claim_deadline_ms
            ) SELECT
                id, queue_name, {column("parent_id")}, {state}, {column("payload")},
                {column("exception_type")}, {column("error_code", column("exception_code"))},
                {column("error_message", column("exception_message"))}, {created_at},
                {updated_at}, {column("reserved_at")}, {column("released_at")},
                {column("claim_owner")}, {column("claim_epoch", "0")}, {column("claim_deadline_ms")}
            FROM work_items_migration_source ORDER BY rowid"""
        )

        if file_table_exists:
            if {"filename", "filepath"}.issubset(file_columns):
                conn.execute(
                    """INSERT INTO work_item_files
                    (id, work_item_id, name, original_name, file_path, created_at)
                    SELECT lower(hex(randomblob(16))), work_item_id, filename, filename,
                           filepath, COALESCE(created_at, CURRENT_TIMESTAMP)
                    FROM work_item_files_migration_source ORDER BY rowid"""
                )
            elif {"id", "name", "file_path"}.issubset(file_columns):
                original_name = "original_name" if "original_name" in file_columns else "name"
                conn.execute(
                    f"""INSERT INTO work_item_files
                    (id, work_item_id, name, original_name, file_path, created_at)
                    SELECT id, work_item_id, name, {original_name}, file_path,
                           COALESCE(created_at, CURRENT_TIMESTAMP)
                    FROM work_item_files_migration_source ORDER BY rowid"""
                )
            conn.execute("DROP TABLE work_item_files_migration_source")
        conn.execute("DROP TABLE work_items_migration_source")

    def _now(self) -> str:
        """Get current UTC timestamp as ISO string."""
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _public_state(db_state: str) -> str:
        """Normalize DB state to API/public state values."""
        if db_state == "RESERVED":
            return State.IN_PROGRESS.value
        return db_state

    def _normalize_payload(self, payload: str | None) -> JSONType:
        if payload is None:
            return None
        try:
            return json.loads(payload)
        except (TypeError, ValueError) as error:
            raise ValueError("Malformed stored work item payload") from error

    def _require_item(self, conn: sqlite3.Connection, item_id: str) -> None:
        if conn.execute("SELECT 1 FROM work_items WHERE id = ?", (item_id,)).fetchone() is None:
            raise ValueError(f"Work item not found: {item_id}")

    def _item_directory(self, item_id: str) -> Path:
        return resolve_item_directory(self._files_dir, item_id)

    def _stored_attachment_path(self, item_id: str, name: str, file_path: str) -> Path:
        expected = resolve_attachment_path(self._item_directory(item_id), name)
        if Path(file_path).resolve() != expected:
            raise ValueError(f"Invalid stored attachment path for {name}")
        return expected

    @staticmethod
    def _ordinary_queue(conn: sqlite3.Connection, queue_name: str) -> None:
        if conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == 7:
            if conn.execute(
                "SELECT 1 FROM recovery_scope_v1 WHERE queue=?", (queue_name,)
            ).fetchone():
                raise ClaimRejected("Use the recovery API for this queue")

    @staticmethod
    def _legacy_mutation(conn: sqlite3.Connection, item_id: str) -> None:
        # Serialize the check with the mutation, including filesystem effects.
        # Once fenced, even terminal items cannot be changed through ID-only APIs.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT claim_epoch,queue_name FROM work_items WHERE id=?", (item_id,)
        ).fetchone()
        if row is not None:
            SQLiteAdapter._ordinary_queue(conn, row[1])
        if row is not None and row[0] > 0:
            raise ClaimRejected("fenced Work Item requires current owner and epoch")

    @staticmethod
    def _clock_ms(conn: sqlite3.Connection) -> int:
        return conn.execute(
            "SELECT CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)"
        ).fetchone()[0]

    def _require_claim(self, conn: sqlite3.Connection, claim: WorkItemClaim) -> None:
        if not isinstance(claim, WorkItemClaim):
            raise ClaimRejected("typed Work Item claim required")
        row = conn.execute(
            "SELECT 1 FROM work_items WHERE id=? AND queue_name=? AND state=? "
            "AND claim_owner=? AND claim_epoch=? AND claim_deadline_ms>?",
            (
                claim.item_id,
                self._queue_name,
                State.IN_PROGRESS.value,
                claim.owner_id,
                claim.epoch,
                self._clock_ms(conn),
            ),
        ).fetchone()
        if row is None:
            raise ClaimRejected("Work Item claim is not current")

    def reserve_fenced(
        self, owner_id: str, *, lease_seconds: int, reclaim_expired: bool = True
    ) -> WorkItemClaim:
        """Claim using DB time. Disable redelivery for work awaiting reconciliation.

        The option applies to this call. Every consumer of a queue with uncertain
        external effects must follow the same policy.
        """
        validate_owner(owner_id)
        validate_lease(lease_seconds)
        if not isinstance(reclaim_expired, bool):
            raise ValueError("reclaim_expired must be a boolean")
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ordinary_queue(conn, self._queue_name)
            now_ms = self._clock_ms(conn)
            row = conn.execute(
                "SELECT id, claim_epoch FROM work_items WHERE queue_name=? AND "
                "(state=? OR (? AND state=? AND claim_epoch>0 AND claim_deadline_ms<=?)) "
                "ORDER BY created_at ASC, rowid ASC LIMIT 1",
                (
                    self._queue_name,
                    State.PENDING.value,
                    reclaim_expired,
                    State.IN_PROGRESS.value,
                    now_ms,
                ),
            ).fetchone()
            if row is None:
                raise EmptyQueue("No claimable Work Item")
            return self._claim_row(conn, row, owner_id, lease_seconds)

    def quarantine_expired_fenced(self, claim: WorkItemClaim, *, evidence_sha256: str) -> bool:
        """Retire one expired ordinary claim for review, without retry or output.

        A trusted controller supplies the exact observed attempt and the digest
        of its retained evidence. FAILED records local abandonment only. The
        external outcome remains unknown. False means this call changed no row.
        """
        if not isinstance(claim, WorkItemClaim):
            raise ClaimRejected("typed Work Item claim required")
        if not isinstance(evidence_sha256, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", evidence_sha256
        ):
            raise ValueError("canonical evidence digest required")
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ordinary_queue(conn, self._queue_name)
            now = self._now()
            changed = conn.execute(
                "UPDATE work_items SET state=?, error_code=?, error_message=?, "
                "released_at=?, updated_at=?, claim_owner=NULL, claim_deadline_ms=NULL "
                "WHERE queue_name=? AND id=? AND state=? AND claim_owner=? AND claim_epoch=? "
                "AND claim_deadline_ms<=?",
                (
                    State.FAILED.value,
                    "EXPIRED_CLAIM_EFFECT_UNKNOWN",
                    f"Expired claim. Reconcile the unknown effect using evidence {evidence_sha256}.",
                    now,
                    now,
                    self._queue_name,
                    claim.item_id,
                    State.IN_PROGRESS.value,
                    claim.owner_id,
                    claim.epoch,
                    self._clock_ms(conn),
                ),
            )
            conn.commit()
            return changed.rowcount == 1

    def _claim_row(
        self, conn: sqlite3.Connection, row: sqlite3.Row, owner_id: str, lease_seconds: int
    ) -> WorkItemClaim:
        claim = WorkItemClaim(row["id"], owner_id, row["claim_epoch"] + 1)
        now = self._now()
        conn.execute(
            "UPDATE work_items SET state=?, claim_owner=?, claim_epoch=?, "
            "claim_deadline_ms=?, reserved_at=?, updated_at=? WHERE id=?",
            (
                State.IN_PROGRESS.value,
                owner_id,
                claim.epoch,
                self._clock_ms(conn) + lease_seconds * 1000,
                now,
                now,
                claim.item_id,
            ),
        )
        return claim

    def renew_fenced(self, claim: WorkItemClaim, *, lease_seconds: int) -> None:
        validate_lease(lease_seconds)
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._require_claim(conn, claim)
            conn.execute(
                "UPDATE work_items SET claim_deadline_ms=? WHERE id=?",
                (self._clock_ms(conn) + lease_seconds * 1000, claim.item_id),
            )
            conn.commit()

    def finish_fenced(
        self,
        claim: WorkItemClaim,
        state: State,
        *,
        outputs: tuple[JSONType, ...] = (),
        message: str | None = None,
    ) -> list[str]:
        """Atomically finish and publish parent-linked JSON outputs, or roll back.

        Output attachments, effect deduplication, reviews and retry/dead-letter
        policy are not implemented by this bounded primitive.
        """
        if state not in (State.DONE, State.FAILED) or (state == State.FAILED and not message):
            raise ValueError("DONE or FAILED with failure message required")
        if len(outputs) > 64:
            raise ValueError("at most 64 output Work Items")
        serialized = [json.dumps(payload, allow_nan=False) for payload in outputs]
        if sum(len(payload.encode()) for payload in serialized) > 256 * 1024:
            raise ValueError("output payload byte limit exceeded")
        ids = [str(uuid.uuid4()) for _ in outputs]
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ordinary_queue(conn, self._queue_name)
            if outputs:
                self._ordinary_queue(conn, self._output_queue_name)
            self._require_claim(conn, claim)
            now = self._now()
            for item_id, payload in zip(ids, serialized, strict=False):
                conn.execute(
                    "INSERT INTO work_items (id,queue_name,parent_id,state,payload,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        item_id,
                        self._output_queue_name,
                        claim.item_id,
                        State.PENDING.value,
                        payload,
                        now,
                        now,
                    ),
                )
            # Recheck expiry at publication after output serialization/insertion.
            self._require_claim(conn, claim)
            conn.execute(
                "UPDATE work_items SET state=?, error_message=?, released_at=?, updated_at=?, "
                "claim_owner=NULL, claim_deadline_ms=NULL WHERE id=?",
                (state.value, message, now, now, claim.item_id),
            )
            conn.commit()
        return ids

    @staticmethod
    def _retry_log_exists(conn: sqlite3.Connection) -> bool:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='actions_fenced_retry_v1'"
        ).fetchone()
        if exists:
            columns = {
                (row[1], row[2].upper(), row[3], row[5])
                for row in conn.execute("PRAGMA table_info(actions_fenced_retry_v1)")
            }
            expected = {
                ("item_id", "TEXT", 1, 1),
                ("epoch", "INTEGER", 1, 2),
                ("record", "TEXT", 1, 0),
                ("format", "TEXT", 1, 0),
                ("created_at", "TEXT", 1, 0),
            }
            if columns != expected:
                raise ValueError("Unknown retry audit schema; no automatic migration")
        return exists is not None

    def retry_fenced(
        self,
        claim: WorkItemClaim,
        *,
        evidence: RetryEvidence,
        verify_receipt: ReceiptVerifier,
        max_claims: int,
    ) -> None:
        # Verification cannot hold a queue writer lock or renew a lost lease.
        verify_retry(claim, evidence, verify_receipt)
        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ordinary_queue(conn, self._queue_name)
            self._require_claim(conn, claim)
            payload = self._normalize_payload(
                conn.execute(
                    "SELECT payload FROM work_items WHERE id=?", (claim.item_id,)
                ).fetchone()[0]
            )
            record = retry_record(claim, evidence, payload, max_claims)
            if not self._retry_log_exists(conn):
                conn.execute(
                    "CREATE TABLE actions_fenced_retry_v1 (item_id TEXT NOT NULL, epoch INTEGER NOT NULL, record TEXT NOT NULL, format TEXT NOT NULL CHECK(format='actions.work-item-retry/v1'), created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(item_id,epoch))"
                )
            conn.execute(
                "INSERT INTO actions_fenced_retry_v1(item_id,epoch,record,format) VALUES (?,?,?,?)",
                (claim.item_id, claim.epoch, json.dumps(record), "actions.work-item-retry/v1"),
            )
            changed = conn.execute(
                "UPDATE work_items SET state=?,claim_owner=NULL,claim_deadline_ms=NULL,updated_at=? WHERE id=? AND claim_deadline_ms>?",
                (State.PENDING.value, self._now(), claim.item_id, self._clock_ms(conn)),
            )
            if changed.rowcount != 1:
                raise ClaimRejected("Work Item claim expired before retry release")
            conn.commit()

    def retry_history(self, item_id: str) -> list[dict]:
        with self._get_conn() as conn:
            if not self._retry_log_exists(conn):
                return []
            rows = conn.execute(
                "SELECT format,record FROM actions_fenced_retry_v1 WHERE item_id=? ORDER BY epoch LIMIT 100",
                (item_id,),
            ).fetchall()
            if any(row["format"] != "actions.work-item-retry/v1" for row in rows):
                raise ValueError("Unknown retry audit format")
            return [json.loads(row["record"]) for row in rows]

    def reserve_input(self) -> str:
        """Reserve the next available input work item."""
        with self._get_conn() as conn:
            for _ in range(3):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self._ordinary_queue(conn, self._queue_name)
                    row = conn.execute(
                        """
                        SELECT id FROM work_items
                        WHERE queue_name = ? AND state = ? AND claim_epoch = 0
                        ORDER BY created_at ASC, rowid ASC
                        LIMIT 1
                        """,
                        (self._queue_name, State.PENDING.value),
                    ).fetchone()

                    if row is None:
                        conn.rollback()
                        raise EmptyQueue(f"No work items available in queue: {self._queue_name}")

                    item_id = row["id"]
                    now = self._now()
                    cursor = conn.execute(
                        """
                        UPDATE work_items
                        SET state = ?, reserved_at = ?, updated_at = ?
                        WHERE id = ? AND queue_name = ? AND state = ?
                        """,
                        (
                            State.IN_PROGRESS.value,
                            now,
                            now,
                            item_id,
                            self._queue_name,
                            State.PENDING.value,
                        ),
                    )
                    if cursor.rowcount == 1:
                        conn.commit()
                        log.debug("Reserved work item %s from queue %s", item_id, self._queue_name)
                        return item_id
                    conn.rollback()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise

            raise EmptyQueue(f"No work items available in queue: {self._queue_name}")

    def release_input(
        self,
        item_id: str,
        state: State,
        exception_type: ExceptionType | None = None,
        code: str | None = None,
        message: str | None = None,
        exception: dict[str, Any] | None = None,
    ) -> None:
        """Release a reserved input work item."""
        if exception is not None:
            if exception_type is not None or code is not None or message is not None:
                raise TypeError(
                    "release_input() received both exception and split exception fields"
                )
            exception_type = exception.get("type")
            code = exception.get("code")
            message = exception.get("message")

        if state not in {State.DONE, State.FAILED}:
            raise ValueError(f"Release state must be DONE or FAILED, got {state}")

        if state == State.FAILED and not message:
            raise ValueError("Exception details required when state=FAILED")

        now = self._now()
        if exception_type is not None:
            exception_code = (
                exception_type.value if hasattr(exception_type, "value") else str(exception_type)
            )
        else:
            exception_code = None

        with self._get_conn() as conn:
            self._legacy_mutation(conn, item_id)
            conn.execute(
                """
                UPDATE work_items
                SET state = ?,
                    exception_type = ?,
                    error_code = ?,
                    error_message = ?,
                    released_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    state.value,
                    exception_code,
                    code,
                    message,
                    now,
                    now,
                    item_id,
                ),
            )
            conn.commit()

        log.debug("Released work item %s with state %s", item_id, state.value)

    def create_output(
        self,
        parent_id: str,
        payload: JSONType | None = None,
    ) -> str:
        """Create a new output work item."""
        item_id = str(uuid.uuid4())
        now = self._now()
        payload_json = json.dumps(payload) if payload is not None else None

        with self._get_conn() as conn:
            self._legacy_mutation(conn, parent_id)
            self._ordinary_queue(conn, self._output_queue_name)
            conn.execute(
                """
                INSERT INTO work_items
                (id, queue_name, parent_id, state, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    self._output_queue_name,
                    parent_id,
                    State.PENDING.value,
                    payload_json,
                    now,
                    now,
                ),
            )
            conn.commit()

        log.debug("Created output work item %s in queue %s", item_id, self._output_queue_name)
        return item_id

    def seed_input(
        self,
        payload: JSONType | None = None,
        files: dict[str, bytes] | None = None,
        queue_name: str | None = None,
    ) -> str:
        """Seed a new input work item into the queue."""
        item_id = str(uuid.uuid4())
        now = self._now()
        target_queue = queue_name or self._queue_name
        payload_json = json.dumps(payload) if payload is not None else None

        with self._get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ordinary_queue(conn, target_queue)
            conn.execute(
                """
                INSERT INTO work_items
                (id, queue_name, state, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    target_queue,
                    State.PENDING.value,
                    payload_json,
                    now,
                    now,
                ),
            )
            conn.commit()

        for name, content in (files or {}).items():
            self.add_file(item_id, name, name, content)

        log.info("Seeded work item %s into queue %s", item_id, target_queue)
        return item_id

    def load_payload(self, item_id: str) -> JSONType:
        """Load the payload of a work item."""
        with self._get_conn() as conn:
            cursor = conn.execute("SELECT payload FROM work_items WHERE id = ?", (item_id,))
            row = cursor.fetchone()

            if row is None:
                raise ValueError(f"Work item not found: {item_id}")

            payload_json = row["payload"]
            return self._normalize_payload(payload_json)

    def save_payload(self, item_id: str, payload: JSONType) -> None:
        """Save the payload of a work item."""
        payload_json = json.dumps(payload) if payload is not None else None
        now = self._now()

        with self._get_conn() as conn:
            self._legacy_mutation(conn, item_id)
            cursor = conn.execute(
                """
                UPDATE work_items
                SET payload = ?, updated_at = ?
                WHERE id = ?
                """,
                (payload_json, now, item_id),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Work item not found: {item_id}")
            conn.commit()

        log.debug("Saved payload for work item %s", item_id)

    def list_files(self, item_id: str) -> list[str]:
        """List files attached to a work item."""
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT name FROM work_item_files WHERE work_item_id = ? ORDER BY name",
                (item_id,),
            )
            return [row["name"] for row in cursor.fetchall()]

    def get_file(self, item_id: str, name: str) -> bytes:
        """Get file content from a work item."""
        resolve_attachment_path(self._item_directory(item_id), name)
        with self._get_conn() as conn:
            cursor = conn.execute(
                "SELECT file_path FROM work_item_files WHERE work_item_id = ? AND name = ?",
                (item_id, name),
            )
            row = cursor.fetchone()

            if row is None:
                raise FileNotFoundError(f"File not found: {name} in work item {item_id}")

            file_path = self._stored_attachment_path(item_id, name, row["file_path"])
            if not file_path.exists():
                raise ValueError(f"File missing from filesystem: {file_path}")

            return file_path.read_bytes()

    def add_file(
        self,
        item_id: str,
        name: str,
        original_name: str,
        content: bytes,
    ) -> None:
        """Add a file to a work item."""
        with self._get_conn() as conn:
            self._legacy_mutation(conn, item_id)
            self._require_item(conn, item_id)
            item_dir = self._item_directory(item_id)
            file_path = resolve_attachment_path(item_dir, name)
            existing = conn.execute(
                "SELECT id FROM work_item_files WHERE work_item_id = ? AND name = ?",
                (item_id, name),
            ).fetchone()
            if existing is not None:
                raise FileExistsError(f"File already exists: {name} in work item {item_id}")

            item_dir.mkdir(parents=True, exist_ok=True)
            file_id = str(uuid.uuid4())
            now = self._now()
            file_path.write_bytes(content)
            conn.execute(
                """
                INSERT INTO work_item_files
                (id, work_item_id, name, original_name, file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (file_id, item_id, name, original_name or name, str(file_path), now),
            )
            conn.commit()

            log.debug("Added file %s to work item %s", name, item_id)

    def remove_file(self, item_id: str, name: str) -> None:
        """Remove a file from a work item."""
        resolve_attachment_path(self._item_directory(item_id), name)
        with self._get_conn() as conn:
            self._legacy_mutation(conn, item_id)
            cursor = conn.execute(
                "SELECT file_path FROM work_item_files WHERE work_item_id = ? AND name = ?",
                (item_id, name),
            )
            row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"File not found: {name} (work item: {item_id})")

            file_path = self._stored_attachment_path(item_id, name, row["file_path"])
            if file_path.exists():
                file_path.unlink()

            conn.execute(
                "DELETE FROM work_item_files WHERE work_item_id = ? AND name = ?",
                (item_id, name),
            )
            conn.commit()

            log.debug("Removed file %s from work item %s", name, item_id)

    def list_items(
        self,
        queue_name: str | None = None,
        state: State | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List work items in a queue."""
        target_queue = queue_name or self._queue_name
        query = "SELECT * FROM work_items WHERE queue_name = ?"
        params: list[Any] = [target_queue]

        if state is not None:
            if state == State.IN_PROGRESS:
                query += " AND (state = ? OR state = 'RESERVED')"
                params.append(State.IN_PROGRESS.value)
            else:
                query += " AND state = ?"
                params.append(state.value)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        with self._get_conn() as conn:
            cursor = conn.execute(query, params)
            items: list[dict[str, Any]] = []
            for row in cursor.fetchall():
                item = dict(row)
                item["id"] = item.pop("id")
                item["state"] = self._public_state(item["state"])
                item["payload"] = self._normalize_payload(item.get("payload"))
                item["files"] = self._files_for_item(item["id"])
                items.append(item)
            return items

    def _files_for_item(self, item_id: str) -> list[str]:
        return self.list_files(item_id)

    def get_item(self, item_id: str) -> dict[str, Any]:
        """Get detailed info about a work item."""
        with self._get_conn() as conn:
            cursor = conn.execute("SELECT * FROM work_items WHERE id = ?", (item_id,))
            row = cursor.fetchone()
            if row is None:
                raise ValueError(f"Work item not found: {item_id}")

            item = dict(row)
            item["id"] = item.pop("id")
            item["state"] = self._public_state(item["state"])
            item["payload"] = self._normalize_payload(item.get("payload"))
            item["files"] = self.list_files(item_id)
            if item.get("created_at") is None:
                item["created_at"] = self._now()
            if item.get("updated_at") is None:
                item["updated_at"] = item.get("created_at")
            item.setdefault("error_code", item.get("error_code"))
            item.setdefault("error_message", item.get("error_message"))
            return item

    def delete_item(self, item_id: str) -> None:
        """Delete a work item and its files."""
        with self._get_conn() as conn:
            self._legacy_mutation(conn, item_id)
            self._require_item(conn, item_id)
            item_dir = self._item_directory(item_id)
            for row in conn.execute(
                "SELECT name, file_path FROM work_item_files WHERE work_item_id = ?", (item_id,)
            ):
                self._stored_attachment_path(item_id, row["name"], row["file_path"])

            if item_dir.exists():
                import shutil

                shutil.rmtree(item_dir)

            conn.execute(
                "DELETE FROM work_item_files WHERE work_item_id = ?",
                (item_id,),
            )
            conn.execute(
                "DELETE FROM work_items WHERE id = ?",
                (item_id,),
            )
            conn.commit()

        log.info("Deleted work item %s", item_id)

    def get_queue_stats(self, queue_name: str | None = None) -> dict[str, int]:
        """Get statistics for a queue."""
        target_queue = queue_name or self._queue_name

        with self._get_conn() as conn:
            cursor = conn.execute(
                """
                SELECT state, COUNT(*) as count
                FROM work_items
                WHERE queue_name = ?
                GROUP BY state
                """,
                (target_queue,),
            )

            stats = {
                "pending": 0,
                "in_progress": 0,
                "done": 0,
                "failed": 0,
                "total": 0,
            }

            for row in cursor.fetchall():
                state = row["state"]
                state_value = self._public_state(state)
                count = row["count"]
                if state_value == State.PENDING.value:
                    stats["pending"] += count
                elif state_value == State.IN_PROGRESS.value:
                    stats["in_progress"] += count
                elif state_value == State.DONE.value:
                    stats["done"] += count
                elif state_value == State.FAILED.value:
                    stats["failed"] += count
                stats["total"] += count

            return stats

    def recover_orphaned_work_items(self) -> list[str]:
        """Recover orphaned work items and return recovered IDs."""
        cutoff = datetime.now(timezone.utc).timestamp() - (self._orphan_timeout_minutes * 60)
        with self._get_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, reserved_at FROM work_items
                WHERE state = ? AND reserved_at IS NOT NULL AND claim_epoch = 0
                """,
                (State.IN_PROGRESS.value,),
            ).fetchall()

            recovered: list[str] = []
            for row in rows:
                reserved_at = row["reserved_at"]
                if not reserved_at:
                    continue
                try:
                    reserved_ts = datetime.fromisoformat(reserved_at).timestamp()
                except (TypeError, ValueError):
                    continue
                if reserved_ts < cutoff:
                    item_id = row["id"]
                    changed = conn.execute(
                        """
                        UPDATE work_items
                        SET state = ?, reserved_at = NULL
                        WHERE id = ? AND claim_epoch = 0 AND state = ?
                        """,
                        (State.PENDING.value, item_id, State.IN_PROGRESS.value),
                    )
                    if changed.rowcount == 1:
                        recovered.append(item_id)

            conn.commit()
            return recovered
