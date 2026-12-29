"""
Work Items API endpoints for the Action Server.

Provides REST endpoints for managing work items that can be used
by producer-consumer automation workflows.
"""

import logging
import sqlite3
from contextlib import closing, contextmanager
from typing import Annotated, Any

import fastapi
from fastapi import File, UploadFile
from fastapi.routing import APIRouter
from pydantic import BaseModel

from actions.server._settings import get_settings

from ._work_items_import import (
    WorkItemsPackageLoadError,
    WorkItemsPackageUnavailableError,
    load_work_items_types,
)
from ._work_items_paths import validate_attachment_name

log = logging.getLogger(__name__)

work_items_api_router = APIRouter(prefix="/api/work-items")


def _rest_payload(payload: Any) -> dict[str, Any] | None:
    """Project arbitrary library JSON onto the REST object-or-null contract."""
    return payload if isinstance(payload, dict) else None


# Pydantic models for API


class WorkItemCreate(BaseModel):
    """Request to create/seed a work item."""

    payload: dict[str, Any] | None = None
    queue_name: str | None = None


class WorkItemResponse(BaseModel):
    """Response with work item details."""

    id: str
    queue_name: str
    state: str
    payload: dict[str, Any] | None = None
    parent_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    files: list[str] = []
    created_at: str
    updated_at: str


class WorkItemListResponse(BaseModel):
    """Response with list of work items."""

    items: list[WorkItemResponse]
    total: int


class QueueSummary(BaseModel):
    queue_name: str
    total: int


class QueuePage(BaseModel):
    queues: list[QueueSummary]
    next_after: str | None


class QueueStatsResponse(BaseModel):
    """Response with queue statistics."""

    queue_name: str
    pending: int
    in_progress: int
    done: int
    failed: int
    total: int


# Lazy initialization of adapter
_adapter = None


def _support_error(code: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=503,
        detail={"code": code, "message": message},
    )


def _storage_unavailable() -> fastapi.HTTPException:
    return _support_error(
        "work_items_storage_unavailable",
        "Work Items could not access local Runtime storage. Check the Runtime's local storage, then retry.",
    )


@contextmanager
def _map_storage_errors():
    """Translate expected SQLite/filesystem failures without exposing internals."""
    try:
        yield
    except (FileExistsError, FileNotFoundError):
        # Attachment conflicts and missing files are normal API 409/404 responses.
        raise
    except (sqlite3.Error, OSError) as error:
        log.exception("Work Items local Runtime storage operation failed")
        raise _storage_unavailable() from error


def _adapter_type():
    try:
        return load_work_items_types()[0]
    except WorkItemsPackageUnavailableError as error:
        log.warning("Work Items source is unavailable in this Runtime")
        raise _support_error(
            "work_items_runtime_unavailable",
            "Work Items support is missing from this Runtime. Update or reinstall the Runtime, then restart it.",
        ) from error
    except (WorkItemsPackageLoadError, ImportError) as error:
        log.exception("Work Items source could not be loaded by this Runtime")
        raise _support_error(
            "work_items_load_failed",
            "The Runtime found Work Items support but could not load it. Update or reinstall the Runtime, then restart it.",
        ) from error


def _get_adapter():
    global _adapter
    if _adapter is not None:
        return _adapter

    SQLiteAdapter = _adapter_type()
    settings = get_settings()
    db_path = settings.datadir / "workitems.db"
    files_dir = settings.datadir / "work_item_files"

    try:
        _adapter = SQLiteAdapter(
            db_path=str(db_path),
            queue_name="default",
            files_dir=str(files_dir),
        )
    except (sqlite3.Error, OSError, ValueError) as error:
        log.exception("Work Items local Runtime storage could not be initialized")
        raise _storage_unavailable() from error
    return _adapter


def _check_adapter():
    """Get adapter or raise 503 if not available."""
    return _get_adapter()


@work_items_api_router.post("", response_model=WorkItemResponse)
async def create_work_item(request: WorkItemCreate):
    """
    Seed a new input work item into the queue.

    This is typically used by producer tasks to create work for consumers.
    """
    adapter = _check_adapter()

    with _map_storage_errors():
        item_id = adapter.seed_input(
            payload=request.payload,
            queue_name=request.queue_name,
        )

        item = adapter.get_item(item_id)
    return WorkItemResponse(
        id=item["id"],
        queue_name=item["queue_name"],
        state=item["state"],
        payload=_rest_payload(item.get("payload")),
        parent_id=item.get("parent_id"),
        error_code=item.get("error_code"),
        error_message=item.get("error_message"),
        files=item.get("files", []),
        created_at=item["created_at"],
        updated_at=item["updated_at"],
    )


@work_items_api_router.get("", response_model=WorkItemListResponse)
async def list_work_items(
    queue_name: str | None = None,
    state: str | None = None,
    limit: int = 100,
):
    """
    List work items in a queue.

    Args:
        queue_name: Queue to list (default: default)
        state: Filter by state (PENDING, IN_PROGRESS, DONE, FAILED)
        limit: Maximum items to return
    """
    adapter = _check_adapter()

    # Convert state string to enum if provided
    state_enum = None
    if state:
        try:
            _, State = load_work_items_types()

            state_enum = State(state.upper())
        except (ValueError, ImportError):
            raise fastapi.HTTPException(
                status_code=400, detail=f"Invalid state: {state}"
            )

    try:
        with _map_storage_errors():
            items = adapter.list_items(
                queue_name=queue_name,
                state=state_enum,
                limit=limit,
            )
    except ValueError as error:
        log.exception("Work Items list contains invalid persisted data")
        raise _storage_unavailable() from error

    response_items = [
        WorkItemResponse(
            id=item["id"],
            queue_name=item["queue_name"],
            state=item["state"],
            payload=_rest_payload(item.get("payload")),
            parent_id=item.get("parent_id"),
            error_code=item.get("error_code"),
            error_message=item.get("error_message"),
            files=item.get("files", []),
            created_at=item["created_at"],
            updated_at=item["updated_at"],
        )
        for item in items
    ]

    return WorkItemListResponse(
        items=response_items,
        total=len(response_items),
    )


@work_items_api_router.get("/stats", response_model=QueueStatsResponse)
async def get_queue_stats(queue_name: str | None = None):
    """Get statistics for a queue."""
    adapter = _check_adapter()

    queue = queue_name or "default"
    with _map_storage_errors():
        stats = adapter.get_queue_stats(queue_name=queue)

    return QueueStatsResponse(
        queue_name=queue,
        **stats,
    )


@work_items_api_router.get("/queues", response_model=QueuePage)
def list_work_item_queues(
    after: str = "",
    limit: Annotated[int, fastapi.Query(ge=1, le=1000)] = 1000,
) -> QueuePage:
    """Page ordinary local queues without opening item payloads or attachments."""
    _adapter_type()
    database = get_settings().datadir / "workitems.db"
    if not database.exists():
        return QueuePage(queues=[], next_after=None)
    with _map_storage_errors(), closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    ) as db:
        db.execute("BEGIN")
        version = db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        if version not in (6, 7):
            raise _storage_unavailable()
        query = "SELECT queue_name, COUNT(*) FROM work_items WHERE queue_name > ?"
        if version == 7:
            query += " AND queue_name NOT IN (SELECT queue FROM recovery_scope_v1)"
        query += " GROUP BY queue_name ORDER BY queue_name LIMIT ?"
        rows = db.execute(query, (after, limit + 1)).fetchall()
    return QueuePage(
        queues=[QueueSummary(queue_name=name, total=n) for name, n in rows[:limit]],
        next_after=rows[limit - 1][0] if len(rows) > limit else None,
    )


@work_items_api_router.get("/{item_id}", response_model=WorkItemResponse)
async def get_work_item(item_id: str):
    """Get details of a specific work item."""
    adapter = _check_adapter()

    try:
        with _map_storage_errors():
            item = adapter.get_item(item_id)
    except ValueError as error:
        if str(error) == f"Work item not found: {item_id}":
            raise fastapi.HTTPException(
                status_code=404, detail=f"Work item not found: {item_id}"
            ) from error
        log.exception("Work Items detail contains invalid persisted data")
        raise _storage_unavailable() from error

    return WorkItemResponse(
        id=item["id"],
        queue_name=item["queue_name"],
        state=item["state"],
        payload=_rest_payload(item.get("payload")),
        parent_id=item.get("parent_id"),
        error_code=item.get("error_code"),
        error_message=item.get("error_message"),
        files=item.get("files", []),
        created_at=item["created_at"],
        updated_at=item["updated_at"],
    )


@work_items_api_router.delete("/{item_id}")
async def delete_work_item(item_id: str):
    """Delete a work item and its files."""
    adapter = _check_adapter()

    try:
        with _map_storage_errors():
            adapter.delete_item(item_id)
    except ValueError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"Work item not found: {item_id}"
        )

    return {"status": "deleted", "id": item_id}


@work_items_api_router.post("/{item_id}/files")
async def upload_file(
    item_id: str,
    file: Annotated[UploadFile, File()],
):
    """
    Upload a file attachment to a work item.
    """
    adapter = _check_adapter()

    try:
        with _map_storage_errors():
            adapter.get_item(item_id)
    except ValueError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"Work item not found: {item_id}"
        )

    name = file.filename or "unnamed"
    try:
        validate_attachment_name(name)
        content = await file.read()
        with _map_storage_errors():
            adapter.add_file(
                item_id=item_id,
                name=name,
                original_name=name,
                content=content,
            )
    except ValueError:
        raise fastapi.HTTPException(status_code=400, detail="Invalid attachment name")
    except FileExistsError:
        raise fastapi.HTTPException(
            status_code=409, detail=f"File already exists: {name}"
        )

    return {
        "status": "uploaded",
        "item_id": item_id,
        "filename": file.filename,
        "size": len(content),
    }


@work_items_api_router.get("/{item_id}/files")
async def list_files(item_id: str):
    """List files attached to a work item."""
    adapter = _check_adapter()

    try:
        with _map_storage_errors():
            adapter.get_item(item_id)
    except ValueError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"Work item not found: {item_id}"
        )

    with _map_storage_errors():
        files = adapter.list_files(item_id)
    return {"item_id": item_id, "files": files}


@work_items_api_router.get("/{item_id}/files/{filename}")
async def download_file(item_id: str, filename: str):
    """Download a file from a work item."""
    adapter = _check_adapter()

    try:
        validate_attachment_name(filename)
    except ValueError:
        raise fastapi.HTTPException(status_code=400, detail="Invalid attachment name")

    try:
        with _map_storage_errors():
            content = adapter.get_file(item_id, filename)
    except (ValueError, FileNotFoundError):
        raise fastapi.HTTPException(
            status_code=404, detail=f"File not found: {filename} in work item {item_id}"
        )

    from fastapi.responses import Response

    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@work_items_api_router.delete("/{item_id}/files/{filename}")
async def delete_file(item_id: str, filename: str):
    """Delete a file from a work item."""
    adapter = _check_adapter()

    try:
        validate_attachment_name(filename)
    except ValueError:
        raise fastapi.HTTPException(status_code=400, detail="Invalid attachment name")

    try:
        with _map_storage_errors():
            adapter.get_item(item_id)
    except ValueError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"Work item not found: {item_id}"
        )

    try:
        with _map_storage_errors():
            adapter.remove_file(item_id, filename)
    except FileNotFoundError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"File not found: {filename} in work item {item_id}"
        )
    except ValueError:
        raise fastapi.HTTPException(
            status_code=404, detail=f"File not found: {filename} in work item {item_id}"
        )
    return {
        "status": "deleted",
        "item_id": item_id,
        "filename": filename,
    }
