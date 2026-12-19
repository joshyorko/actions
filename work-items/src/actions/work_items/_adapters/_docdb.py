"""DocumentDB-based work item adapter for MongoDB-compatible databases.

Features:
- MongoDB-wire protocol compatibility
- Collection-based work item storage with TTL indexes
- Connection pooling
- Orphaned work item recovery
- Atomic operations using findAndModify

Usage::

    from actions.work_items import inputs

    # Set environment variables
    os.environ["RC_WORKITEM_ADAPTER"] = "actions.work_items.DocumentDBAdapter"
    os.environ["DOCDB_URI"] = "mongodb://localhost:27017"
    os.environ["DOCDB_DATABASE"] = "workitems"

    # Use work items as normal
    for item in inputs:
        # Process work item...
        pass
"""

import base64
import hashlib
import logging
import os
import uuid
from collections.abc import Iterator, MutableMapping
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from .._exceptions import ApplicationException, EmptyQueue
from .._support import with_retry

# Import from local modules for drop-in replacement functionality
from .._types import ExceptionType, JSONType, State
from .._utils import required_env
from ._base import BaseAdapter

LOGGER = logging.getLogger(__name__)
_AUTHORITY = "actions.work-items.queue-authority/v1"

# Try to import pymongo
try:  # pragma: no cover - optional dependency
    from gridfs import GridFS  # type: ignore[import-not-found]
    from pymongo import (  # type: ignore[import-not-found]
        ASCENDING,
        MongoClient,
        ReturnDocument,
    )
    from pymongo.errors import (
        ConnectionFailure as _ConnectionFailure,  # type: ignore[import-not-found]
    )
    from pymongo.errors import (
        OperationFailure as _OperationFailure,  # type: ignore[import-not-found]
    )
    from pymongo.write_concern import WriteConcern

    _pymongo_available = True
except ImportError:  # pragma: no cover

    def _raise_pymongo_import_error(*args, **kwargs):
        raise ImportError(
            "DocumentDB support requires the pymongo package. "
            "Install it with: pip install actions-work-items[docdb]"
        )

    GridFS = _raise_pymongo_import_error  # type: ignore[assignment,misc]
    MongoClient = _raise_pymongo_import_error  # type: ignore[assignment,misc]
    ReturnDocument = _raise_pymongo_import_error  # type: ignore[assignment,misc]
    ASCENDING = _raise_pymongo_import_error  # type: ignore[assignment,misc]

    class _ConnectionFailure(Exception):  # type: ignore[no-redef]
        """Fallback connection failure when pymongo is unavailable."""

        def __init__(self, *args, **kwargs):
            _raise_pymongo_import_error()

    class _OperationFailure(Exception):  # type: ignore[no-redef]
        """Fallback operation failure when pymongo is unavailable."""

        def __init__(self, *args, **kwargs):
            _raise_pymongo_import_error()

    WriteConcern = _raise_pymongo_import_error
    _pymongo_available = False


ConnectionFailure = _ConnectionFailure
OperationFailure = _OperationFailure

# File size threshold for GridFS (1MB)
GRIDFS_THRESHOLD = 1_000_000


class ProcessingState(str, Enum):
    """Lifecycle states tracked in DocumentDB collection."""

    PENDING = "PENDING"
    RESERVED = "RESERVED"
    COMPLETED = State.DONE.value  # "COMPLETED"
    FAILED = State.FAILED.value  # "FAILED"


class DatabaseTemporarilyUnavailable(ApplicationException):
    """Database is temporarily unavailable."""


class DocumentDBAdapter(BaseAdapter):
    """MongoDB/DocumentDB-backed work item adapter.

    Work Item Document Schema:
        {
            "_id": ObjectId("..."),
            "item_id": "uuid-string",
            "queue_name": "queue_name",
            "parent_id": "parent-uuid",
            "state": "PENDING|RESERVED|COMPLETED|FAILED",
            "payload": {...},
            "files": {
                "small_file.txt": "base64-content",
                "large_file.zip": {"gridfs_id": ObjectId(...)}
            },
            "exception": {"type": "...", "code": "...", "message": "..."},
            "timestamps": {
                "created_at": ISODate("..."),
                "reserved_at": ISODate("..."),
                "released_at": ISODate("...")
            }
        }

    Environment Variables:
        DOCDB_URI: MongoDB connection URI (required)
        DOCDB_DATABASE: Database name (required)
        RC_WORKITEM_QUEUE_NAME: Queue identifier (default: default)
        RC_WORKITEM_OUTPUT_QUEUE_NAME: Output queue name (optional; if explicitly set, this
            value is used. Otherwise, the effective default is {queue_name}_output when
            RC_WORKITEM_AUTO_APPEND_OUTPUT_SUFFIX is true, or {queue_name} when it is false)
        RC_WORKITEM_AUTO_APPEND_OUTPUT_SUFFIX: Auto-append _output when no output queue is set
            (default: true). When false and no explicit output queue is set, outputs are created
            in the input queue and can be consumed again by reserve_input().
        RC_WORKITEM_FILES_DIR: Files directory (default: devdata/work_item_files)
        RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES: Orphan timeout (default: 30)

    lazydocs: ignore
    """

    def __init__(self, auto_append_output_suffix: bool | None = None):
        """Initialize DocumentDBAdapter.

        Args:
            auto_append_output_suffix: Whether to default output queue names to
                ``{queue_name}_output`` when ``RC_WORKITEM_OUTPUT_QUEUE_NAME`` is not set.
                If omitted, ``RC_WORKITEM_AUTO_APPEND_OUTPUT_SUFFIX`` controls the behavior.

        Raises:
            ImportError: If pymongo package not installed
            ApplicationException: If connection fails
        """
        if not _pymongo_available:
            raise ImportError(
                "DocumentDB support requires the pymongo package. "
                "Install it with: pip install actions-work-items[docdb]"
            )

        # Load configuration
        self.docdb_uri = os.getenv("DOCDB_URI")
        if not self.docdb_uri:
            # Try to construct from components
            host = os.getenv("DOCDB_HOSTNAME")
            port = os.getenv("DOCDB_PORT", "27017")
            username = os.getenv("DOCDB_USERNAME")
            password = os.getenv("DOCDB_PASSWORD")

            if host and username and password:
                self.docdb_uri = (
                    f"mongodb://{quote_plus(username)}:{quote_plus(password)}@{host}:{port}"
                )
            elif host:
                self.docdb_uri = f"mongodb://{host}:{port}"
            else:
                # Fallback to required_env to raise the error if still missing
                self.docdb_uri = required_env("DOCDB_URI")

        if self.docdb_uri.lower().startswith("mongodb+srv://"):
            from dns.version import hexversion

            if hexversion < 0x020900F0:
                raise ImportError(
                    "MongoDB SRV requires dnspython>=2.9.0 (Python>=3.11). "
                    "On Python 3.10, use an explicit mongodb:// seed list."
                )

        self.docdb_database = required_env("DOCDB_DATABASE")
        self.queue_name = os.getenv("RC_WORKITEM_QUEUE_NAME", "default")
        if auto_append_output_suffix is None:
            auto_append_output_suffix_env = os.getenv("RC_WORKITEM_AUTO_APPEND_OUTPUT_SUFFIX")
            if auto_append_output_suffix_env is None:
                auto_append_output_suffix = True
            else:
                auto_append_output_suffix = auto_append_output_suffix_env.strip().lower() not in {
                    "0",
                    "false",
                    "no",
                    "off",
                }
        self.auto_append_output_suffix = auto_append_output_suffix
        default_output_queue_name = (
            f"{self.queue_name}_output" if self.auto_append_output_suffix else self.queue_name
        )
        output_queue_name = os.getenv("RC_WORKITEM_OUTPUT_QUEUE_NAME")
        if output_queue_name:
            # Treat blank or whitespace-only explicit values as unset so collection names stay valid.
            self.output_queue_name = output_queue_name.strip() or default_output_queue_name
        else:
            self.output_queue_name = default_output_queue_name
        if self.output_queue_name == self.queue_name:
            LOGGER.warning(
                "DocumentDB output queue matches input queue %r; created outputs may be "
                "reserved again as inputs unless the workflow stops or uses an explicit "
                "RC_WORKITEM_OUTPUT_QUEUE_NAME.",
                self.queue_name,
            )
        self.files_dir = Path(os.getenv("RC_WORKITEM_FILES_DIR", "devdata/work_item_files"))
        self.orphan_timeout_minutes = int(os.getenv("RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES", "30"))
        self.file_threshold = int(
            os.getenv("RC_WORKITEM_FILE_SIZE_THRESHOLD", str(GRIDFS_THRESHOLD))
        )

        # Create files directory
        self.files_dir.mkdir(parents=True, exist_ok=True)

        # Initialize connection
        try:
            self._client = MongoClient(
                self.docdb_uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=10000,
                maxPoolSize=50,
            )

            # Test connection
            self._client.admin.command("ping")

            self._db = self._client[self.docdb_database]
            self._init_collections()

            LOGGER.info(
                "DocumentDBAdapter initialized: db=%s, queue=%s",
                self.docdb_database,
                self.queue_name,
            )
        except Exception as e:
            LOGGER.critical("Failed to connect to DocumentDB: %s", e)
            raise ApplicationException(f"DocumentDB connection failed: {e}") from e

    def _init_collections(self):
        """Initialize collections and indexes."""
        # Create indexes for input queue
        coll = self._db[f"{self.queue_name}_work_items"]
        coll.create_index([("item_id", ASCENDING)], unique=True)
        coll.create_index(
            [
                ("queue_name", ASCENDING),
                ("state", ASCENDING),
                ("timestamps.created_at", ASCENDING),
            ]
        )

        # Create indexes for output queue
        output_coll = self._db[f"{self.output_queue_name}_work_items"]
        output_coll.create_index([("item_id", ASCENDING)], unique=True)
        output_coll.create_index(
            [
                ("queue_name", ASCENDING),
                ("state", ASCENDING),
                ("timestamps.created_at", ASCENDING),
            ]
        )

        # Initialize GridFS
        self._gridfs = GridFS(self._db)

    def _collection(self, queue: str | None = None):
        """Get collection for queue with document post-processing."""
        queue_name = queue or self.queue_name
        self._guard_legacy_queue(queue_name)
        return _CollectionWrapper(
            self._db[f"{queue_name}_work_items"],
            guard=lambda: self._bind_legacy_queue(queue_name),
        )

    def _guard_legacy_queue(self, queue_name: str):
        coll = self._db[f"{queue_name}_work_items"]
        marker = coll.find_one({"_id": _AUTHORITY})
        if marker is not None and marker.get("mode") != "legacy":
            from .._fencing import ClaimRejected

            raise ClaimRejected("legacy queue access is disabled for an enrolled recovery queue")

    def _bind_legacy_queue(self, queue_name: str) -> None:
        """Compete with recovery enrollment for one immutable per-queue record."""
        from .._fencing import ClaimRejected

        coll = self._db[f"{queue_name}_work_items"].with_options(
            write_concern=WriteConcern("majority")
        )
        marker = coll.find_one_and_update(
            {"_id": _AUTHORITY},
            {"$setOnInsert": {"mode": "legacy"}},
            upsert=True,
            return_document=True,
        )
        if marker.get("mode") != "legacy":
            raise ClaimRejected("legacy queue access is disabled for an enrolled recovery queue")

    @staticmethod
    def _make_file_key(name: str) -> str:
        return hashlib.sha1(name.encode("utf-8")).hexdigest()

    def _get_file_entry(self, doc: dict[str, Any], name: str) -> tuple[str, dict[str, Any]]:
        files_dict = doc.get("files", {}) or {}

        if isinstance(files_dict, _FilesView):
            try:
                return files_dict.resolve(name)
            except KeyError as exc:
                raise FileNotFoundError(f"File not found: {name}") from exc

        if not isinstance(files_dict, dict):
            raise FileNotFoundError(f"File not found: {name}")

        if name in files_dict:
            value = files_dict[name]
            if isinstance(value, dict):
                entry = {"name": name, **value}
            else:
                entry = {"name": name, "storage": "inline", "content": value}
            return name, entry

        for key, entry in files_dict.items():
            if isinstance(entry, dict) and entry.get("name") == name:
                return key, entry

        raise FileNotFoundError(f"File not found: {name}")

    def _resolve_item_queue(self, item_id: str) -> str:
        """Find which queue contains the work item."""
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("nonempty item ID required")
        # Check input queue
        if self._collection().find_one({"item_id": item_id}):
            return self.queue_name

        # Check output queue
        if self._collection(queue=self.output_queue_name).find_one({"item_id": item_id}):
            return self.output_queue_name

        raise ValueError(f"Work item not found: {item_id}")

    @staticmethod
    def _public_state(state: str | None) -> str:
        if state == ProcessingState.RESERVED.value:
            return State.IN_PROGRESS.value
        if state in {ProcessingState.COMPLETED.value, "COMPLETED"}:
            return State.DONE.value
        return state or State.PENDING.value

    @staticmethod
    def _to_iso(value: Any) -> str:
        if value is None:
            return datetime.now(timezone.utc).isoformat()
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    def _files_for_item(self, doc: dict[str, Any]) -> list[str]:
        files_field = doc.get("files")
        if isinstance(files_field, _FilesView):
            return list(files_field)

        files_dict = files_field or {}
        if not isinstance(files_dict, dict):
            return []

        filenames: list[str] = []
        for key, entry in files_dict.items():
            if isinstance(entry, dict):
                name = entry.get("name", key)
                if name is not None:
                    filenames.append(name)
            else:
                filenames.append(key)
        return filenames

    def _item_to_api(self, doc: dict[str, Any]) -> dict[str, Any]:
        timestamps = doc.get("timestamps", {}) or {}
        created_value = timestamps.get("created_at") or doc.get("created_at")
        reserved_value = timestamps.get("reserved_at") or doc.get("reserved_at")
        released_value = timestamps.get("released_at") or doc.get("released_at")
        created_at = self._to_iso(created_value)
        updated_at = self._to_iso(released_value or reserved_value or created_value)

        exception = doc.get("exception") or {}
        if isinstance(exception, list):
            exception = {}
        error_code = exception.get("code") or doc.get("error_code") or doc.get("exception_code")
        error_message = (
            exception.get("message") or doc.get("error_message") or doc.get("exception_message")
        )

        return {
            "id": doc["item_id"],
            "queue_name": doc.get("queue_name", self.queue_name),
            "state": self._public_state(doc.get("state")),
            "payload": doc.get("payload", {}),
            "parent_id": doc.get("parent_id"),
            "error_code": error_code,
            "error_message": error_message,
            "files": self._files_for_item(doc),
            "created_at": created_at,
            "updated_at": updated_at,
        }

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def reserve_input(self) -> str:
        """Reserve next pending work item.

        Uses findAndModify for atomic reservation.

        Returns:
            str: Work item ID

        Raises:
            EmptyQueue: No pending work items available
        """
        LOGGER.debug("Reserving next input work item from queue: %s", self.queue_name)

        try:
            coll = self._collection()
            doc = coll.find_one_and_update(
                {"queue_name": self.queue_name, "state": ProcessingState.PENDING.value},
                {
                    "$set": {
                        "state": ProcessingState.RESERVED.value,
                        "timestamps.reserved_at": datetime.now(timezone.utc),
                    }
                },
                sort=[("timestamps.created_at", ASCENDING)],
                return_document=ReturnDocument.AFTER,
            )

            if not doc:
                raise EmptyQueue(f"No work items in queue: {self.queue_name}")

            item_id = doc["item_id"]
            LOGGER.info("Reserved input work item: %s", item_id)
            return item_id

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def release_input(
        self,
        item_id: str,
        state: State,
        exception_type: ExceptionType | None = None,
        code: str | None = None,
        message: str | None = None,
        exception: dict[str, Any] | None = None,
    ) -> None:
        """Release work item with terminal state.

        Args:
            item_id: Work item ID
            state: Terminal state (State.DONE or State.FAILED)
            exception_type: Exception type for failed release
            code: Error code for failed release
            message: Error message for failed release
        """
        if exception is not None:
            if exception_type is not None or code is not None or message is not None:
                raise TypeError(
                    "release_input() received both exception and split exception fields"
                )
            exception_type = exception

        legacy_exception = None
        if isinstance(exception_type, dict):
            legacy_exception = exception_type
            exception_type = legacy_exception.get("type")
            if message is None:
                message = legacy_exception.get("message")
            if code is None:
                code = legacy_exception.get("code")

        if state not in (State.DONE, State.FAILED):
            raise ValueError(f"Release state must be DONE or FAILED, got {state}")

        if state == State.FAILED and not (exception_type or message):
            raise ValueError("Exception details required when state=FAILED")

        try:
            queue_name = self._resolve_item_queue(item_id)
            coll = self._collection(queue=queue_name)
            update: dict[str, dict[str, Any]] = {
                "$set": {
                    "state": state.value,
                    "timestamps.released_at": datetime.now(timezone.utc),
                }
            }

            if state == State.FAILED:
                exception_payload = dict(legacy_exception or {})
                exception_payload.update(
                    {
                        "type": str(
                            exception_type.value
                            if hasattr(exception_type, "value")
                            else exception_type
                        )
                        or "UnknownException",
                        "code": str(code or ""),
                        "message": str(message or ""),
                    }
                )
                update["$set"]["exception"] = exception_payload
            else:
                update.setdefault("$unset", {})
                update["$unset"]["exception"] = ""

            coll.update_one({"item_id": item_id}, update)

            log_func = LOGGER.error if state == State.FAILED else LOGGER.info
            log_func(
                "Released work item %s with state %s",
                item_id,
                state.value,
            )

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def create_output(self, parent_id: str | None, payload: JSONType | None = None) -> str:
        """Create new output work item.

        Args:
            parent_id: Parent work item ID
            payload: JSON payload data

        Returns:
            str: New work item ID
        """
        item_id = str(uuid.uuid4())
        payload_data = payload if payload is not None else {}

        LOGGER.debug(
            "Creating output work item for parent %s in queue %s",
            parent_id or "None",
            self.output_queue_name,
        )

        try:
            coll = self._collection(queue=self.output_queue_name)
            doc = {
                "item_id": item_id,
                "queue_name": self.output_queue_name,
                "parent_id": parent_id,
                "state": ProcessingState.PENDING.value,
                "payload": payload_data,
                "files": {},
                "timestamps": {"created_at": datetime.now(timezone.utc)},
            }
            coll.insert_one(doc)

            LOGGER.info("Created output work item: %s", item_id)
            return item_id

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    def seed_input(
        self,
        payload: JSONType | None = None,
        files: dict[str, bytes] | None = None,
        queue_name: str | None = None,
    ) -> str:
        """Create work item directly in input queue (for testing)."""
        item_id = str(uuid.uuid4())
        payload_data = payload if payload is not None else {}
        target_queue = queue_name or self.queue_name

        try:
            coll = self._collection(queue=target_queue)
            doc = {
                "item_id": item_id,
                "queue_name": target_queue,
                "parent_id": None,
                "state": ProcessingState.PENDING.value,
                "payload": payload_data,
                "files": {},
                "timestamps": {"created_at": datetime.now(timezone.utc)},
            }
            coll.insert_one(doc)

            for file_name, content in (files or {}).items():
                self.add_file(item_id=item_id, name=file_name, content=content)

            LOGGER.debug("Seeded input work item: %s", item_id)
            return item_id

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    def list_items(
        self,
        queue_name: str | None = None,
        state: State | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List work items in a queue."""
        target_queue = queue_name or self.queue_name

        query: dict[str, Any] = {"queue_name": target_queue}
        if state is not None:
            if state == State.IN_PROGRESS:
                query["state"] = {"$in": [ProcessingState.RESERVED.value, State.IN_PROGRESS.value]}
            elif state == State.DONE:
                query["state"] = {"$in": [ProcessingState.COMPLETED.value, State.DONE.value]}
            else:
                query["state"] = state.value

        cursor = (
            self._db[f"{target_queue}_work_items"]
            .find(query)
            .sort("timestamps.created_at", -1)
            .limit(limit)
        )

        return [self._item_to_api(doc) for doc in cursor]

    def get_item(self, item_id: str) -> dict[str, Any]:
        """Get detailed info about a work item."""
        queue_name = self._resolve_item_queue(item_id)
        coll = self._collection(queue=queue_name)
        doc = coll.find_one({"item_id": item_id})
        if doc is None:
            raise ValueError(f"Work item not found: {item_id}")

        return self._item_to_api(doc)

    def delete_item(self, item_id: str) -> None:
        """Delete a work item and its files."""
        queue_name = self._resolve_item_queue(item_id)
        self._bind_legacy_queue(queue_name)
        raw_coll = self._db[f"{queue_name}_work_items"]

        doc = raw_coll.find_one({"item_id": item_id})
        if doc is None:
            raise ValueError(f"Work item not found: {item_id}")

        files_field = doc.get("files")
        if isinstance(files_field, _FilesView):
            file_items = list(files_field.values())
        elif isinstance(files_field, dict):
            file_items = list(files_field.values())
        else:
            file_items = []

        for file_entry in file_items:
            if isinstance(file_entry, dict):
                gridfs_id = file_entry.get("gridfs_id")
                if gridfs_id is not None:
                    self._gridfs.delete(gridfs_id)

        raw_coll.delete_one({"item_id": item_id})

    def get_queue_stats(self, queue_name: str | None = None) -> dict[str, int]:
        """Get statistics for a queue."""
        target_queue = queue_name or self.queue_name
        collection = self._db[f"{target_queue}_work_items"]

        pending = collection.count_documents(
            {"queue_name": target_queue, "state": State.PENDING.value}
        )
        in_progress = collection.count_documents(
            {
                "queue_name": target_queue,
                "state": {"$in": [ProcessingState.RESERVED.value, State.IN_PROGRESS.value]},
            }
        )
        done = collection.count_documents(
            {
                "queue_name": target_queue,
                "state": {"$in": [ProcessingState.COMPLETED.value, State.DONE.value]},
            }
        )
        failed = collection.count_documents(
            {"queue_name": target_queue, "state": State.FAILED.value}
        )
        total = collection.count_documents({"queue_name": target_queue})

        return {
            "pending": pending,
            "in_progress": in_progress,
            "done": done,
            "failed": failed,
            "total": total,
        }

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def load_payload(self, item_id: str) -> dict:
        """Load JSON payload from work item.

        Args:
            item_id: Work item ID

        Returns:
            dict: JSON payload data

        Raises:
            ValueError: Work item not found
        """
        LOGGER.debug("Loading payload for work item: %s", item_id)

        try:
            queue_name = self._resolve_item_queue(item_id)
            coll = self._collection(queue=queue_name)
            doc = coll.find_one({"item_id": item_id})

            if not doc:
                raise ValueError(f"Work item not found: {item_id}")

            return doc.get("payload", {})

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def save_payload(self, item_id: str, payload: JSONType) -> None:
        """Save JSON payload to work item.

        Args:
            item_id: Work item ID
            payload: JSON payload data

        Raises:
            ValueError: Work item not found
        """
        LOGGER.debug("Saving payload for work item: %s", item_id)

        try:
            queue_name = self._resolve_item_queue(item_id)
            coll = self._collection(queue=queue_name)
            result = coll.update_one({"item_id": item_id}, {"$set": {"payload": payload}})

            if result.matched_count == 0:
                raise ValueError(f"Work item not found: {item_id}")

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def list_files(self, item_id: str) -> list[str]:
        """List file attachments for work item.

        Args:
            item_id: Work item ID

        Returns:
            list[str]: List of filenames
        """
        LOGGER.debug("Listing files for work item: %s", item_id)

        try:
            queue_name = self._resolve_item_queue(item_id)
            coll = self._collection(queue=queue_name)
            doc = coll.find_one({"item_id": item_id})

            if not doc:
                return []

            files_field = doc.get("files")
            if isinstance(files_field, _FilesView):
                return list(files_field)

            files_dict = files_field or {}
            if not isinstance(files_dict, dict):
                return []

            filenames: list[str] = []
            for key, entry in files_dict.items():
                if isinstance(entry, dict):
                    name = entry.get("name", key)
                    if name is not None:
                        filenames.append(name)
                else:
                    filenames.append(key)

            return filenames

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def get_file(self, item_id: str, name: str) -> bytes:
        """Retrieve file content from work item.

        Uses hybrid storage: inline for <1MB, GridFS for larger files.

        Args:
            item_id: Work item ID
            name: Filename

        Returns:
            bytes: File content

        Raises:
            FileNotFoundError: File not found
        """
        LOGGER.debug("Getting file '%s' from work item: %s", name, item_id)

        try:
            queue_name = self._resolve_item_queue(item_id)
            coll = self._collection(queue=queue_name)
            doc = coll.find_one({"item_id": item_id})

            if doc is None:
                raise ValueError(f"Work item not found: {item_id}")

            try:
                _, file_entry = self._get_file_entry(doc, name)
            except FileNotFoundError as exc:
                raise FileNotFoundError(f"File not found: {name} (work item: {item_id})") from exc

            storage = file_entry.get("storage")
            if storage == "gridfs":
                gridfs_id = file_entry.get("gridfs_id")
                if gridfs_id is None:
                    raise FileNotFoundError(
                        f"GridFS reference missing for file: {name} (work item: {item_id})"
                    )
                gridfs_file = self._gridfs.get(gridfs_id)
                return gridfs_file.read()

            if storage == "inline":
                encoded = file_entry.get("content")
                if encoded is None:
                    raise FileNotFoundError(
                        f"Inline content missing for file: {name} (work item: {item_id})"
                    )
                return base64.b64decode(encoded)

            raise FileNotFoundError(f"File not found: {name} (work item: {item_id})")

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def add_file(
        self,
        item_id: str,
        name: str,
        original_name: str | None = None,
        content: bytes | None = None,
    ) -> None:
        """Attach file to work item.

        Uses hybrid storage: inline <1MB, GridFS >1MB.

        Args:
            item_id: Work item ID
            name: Filename
            original_name: Original filename (legacy compatibility)
            content: File content

        Raises:
            FileExistsError: File already exists
        """
        if isinstance(original_name, bytes | bytearray):
            if content is not None:
                raise TypeError(
                    "add_file received unexpected argument combination; "
                    "use signature (item_id, name, original_name, content)"
                )
            content = bytes(original_name)
            original_name = name

        if content is None:
            raise TypeError("File content is required")

        LOGGER.debug("Adding file '%s' to work item %s (%d bytes)", name, item_id, len(content))

        try:
            queue_name = self._resolve_item_queue(item_id)
            self._bind_legacy_queue(queue_name)
            coll = self._collection(queue=queue_name)
            doc = coll.find_one({"item_id": item_id})

            if not doc:
                raise ValueError(f"Work item not found: {item_id}")

            files_field = doc.get("files")
            if isinstance(files_field, _FilesView):
                if name in files_field:
                    raise FileExistsError(f"File already exists: {name}")
            else:
                files_dict = files_field or {}
                if not isinstance(files_dict, dict):
                    files_dict = {}

                if any(
                    (entry.get("name") == name) if isinstance(entry, dict) else key == name
                    for key, entry in files_dict.items()
                ):
                    raise FileExistsError(f"File already exists: {name}")

            file_key = self._make_file_key(name)
            if len(content) > self.file_threshold:
                gridfs_id = self._gridfs.put(content, filename=name)
                file_entry = {
                    "name": name,
                    "storage": "gridfs",
                    "gridfs_id": gridfs_id,
                }
            else:
                file_entry = {
                    "name": name,
                    "storage": "inline",
                    "content": base64.b64encode(content).decode("utf-8"),
                }

            coll.update_one(
                {"item_id": item_id},
                {"$set": {f"files.{file_key}": file_entry}},
            )

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @with_retry(
        max_attempts=3,
        backoff_factor=0.1,
        exceptions=(ConnectionFailure, DatabaseTemporarilyUnavailable),
    )
    def remove_file(self, item_id: str, name: str) -> None:
        """Remove file from work item.

        Deletes from GridFS or inline storage.

        Args:
            item_id: Work item ID
            name: Filename

        Raises:
            FileNotFoundError: File not found
        """
        LOGGER.debug("Removing file '%s' from work item %s", name, item_id)

        try:
            queue_name = self._resolve_item_queue(item_id)
            self._bind_legacy_queue(queue_name)
            coll = self._collection(queue=queue_name)
            doc = coll.find_one({"item_id": item_id})

            if doc is None:
                raise ValueError(f"Work item not found: {item_id}")

            try:
                file_key, file_entry = self._get_file_entry(doc, name)
            except FileNotFoundError as exc:
                raise FileNotFoundError(f"File not found: {name} (work item: {item_id})") from exc

            storage = file_entry.get("storage")
            if storage is None and "gridfs_id" in file_entry:
                storage = "gridfs"

            if storage == "gridfs" and "gridfs_id" in file_entry:
                self._gridfs.delete(file_entry["gridfs_id"])

            coll.update_one({"item_id": item_id}, {"$unset": {f"files.{file_key}": ""}})

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    def recover_orphaned_work_items(self) -> list[str]:
        """Recover orphaned work items beyond timeout.

        Returns:
            list[str]: List of recovered work item IDs
        """
        cutoff_time = datetime.now(timezone.utc) - timedelta(minutes=self.orphan_timeout_minutes)

        LOGGER.info(
            "Recovering orphaned work items (timeout: %d min)",
            self.orphan_timeout_minutes,
        )

        try:
            coll = self._collection()
            self._bind_legacy_queue(self.queue_name)
            expired = {
                "state": ProcessingState.RESERVED.value,
                "timestamps.reserved_at": {"$lt": cutoff_time},
            }
            # Bound this call to its initial candidates, even if workers reserve
            # recovered items again while this call is still in progress.
            candidates = list(coll.find(expired, {"item_id": 1}))
            recovered = []
            for candidate in candidates:
                doc = coll.find_one_and_update(
                    {**expired, "_id": candidate["_id"]},
                    {
                        "$set": {"state": ProcessingState.PENDING.value},
                        "$unset": {"timestamps.reserved_at": ""},
                    },
                    projection={"item_id": 1},
                )
                if doc is not None:
                    recovered.append(doc["item_id"])

            if recovered:
                LOGGER.warning("Recovered %d orphaned work items", len(recovered))

            return recovered

        except ConnectionFailure as e:
            LOGGER.error("MongoDB connection error: %s", e)
            raise DatabaseTemporarilyUnavailable(f"Connection failed: {e}") from e

    @property
    def _config(self) -> "_Config":
        return _Config(self)


class _CollectionWrapper:
    """Wrap PyMongo collections to expose processed documents."""

    _WRITE_METHODS = frozenset(
        {
            "insert_one",
            "insert_many",
            "update_one",
            "update_many",
            "replace_one",
            "delete_one",
            "delete_many",
            "find_one_and_update",
            "find_one_and_replace",
            "find_one_and_delete",
            "bulk_write",
            "drop",
            "drop_index",
            "drop_indexes",
            "rename",
        }
    )

    def __init__(self, collection: Any, guard=None):
        self._collection = collection
        self._guard = guard

    def find_one(self, *args, **kwargs):
        doc = self._collection.find_one(*args, **kwargs)
        return self._transform(doc)

    def find_one_and_update(self, *args, **kwargs):
        if self._guard is not None:
            self._guard()
        doc = self._collection.find_one_and_update(*args, **kwargs)
        return self._transform(doc)

    def _transform(self, doc: dict[str, Any] | None) -> dict[str, Any] | None:
        if doc is None:
            return None

        processed = dict(doc)
        files = processed.get("files")
        if isinstance(files, dict):
            processed["files"] = _FilesView(files)

        return processed

    def __getattr__(self, name: str):
        method = getattr(self._collection, name)
        if self._guard is None or name not in self._WRITE_METHODS:
            return method

        def guarded(*args, **kwargs):
            self._guard()
            return method(*args, **kwargs)

        return guarded


class _FilesView(MutableMapping[str, Any]):
    """Read-only mapping that exposes file metadata by original filename."""

    def __init__(self, raw: dict[str, Any]):
        self._raw = raw or {}

    def __getitem__(self, key: str) -> Any:
        _, entry = self.resolve(key)
        storage = entry.get("storage")
        if storage == "gridfs":
            return {"gridfs_id": entry.get("gridfs_id")}
        if storage == "inline":
            return entry.get("content")
        return entry

    def __setitem__(self, key: str, value: Any) -> None:  # pragma: no cover - read-only view
        raise TypeError("Files view is read-only")

    def __delitem__(self, key: str) -> None:  # pragma: no cover - read-only view
        raise TypeError("Files view is read-only")

    def __iter__(self) -> Iterator[str]:
        yielded: set[str] = set()
        for raw_key, entry in self._raw.items():
            if isinstance(entry, dict) and "name" in entry:
                name = entry["name"]
            else:
                name = raw_key
            if name not in yielded:
                yielded.add(name)
                yield name

    def __len__(self) -> int:
        return sum(1 for _ in self.__iter__())

    def resolve(self, name: str) -> tuple[str, dict[str, Any]]:
        raw_key, entry = self._resolve(name)
        if not isinstance(entry, dict):
            entry = {"name": name, "storage": "inline", "content": entry}
        else:
            entry = dict(entry)
            entry.setdefault("name", name)
        return raw_key, entry

    def _resolve(self, name: str) -> tuple[str, Any]:
        for raw_key, entry in self._raw.items():
            if isinstance(entry, dict) and entry.get("name") == name:
                return raw_key, entry
        if name in self._raw:
            return name, self._raw[name]
        hashed = hashlib.sha1(name.encode("utf-8")).hexdigest()
        if hashed in self._raw:
            return hashed, self._raw[hashed]
        raise KeyError(name)


class _Config:
    def __init__(self, adapter: "DocumentDBAdapter"):
        self.queue = adapter.queue_name
        self.file_threshold = adapter.file_threshold
