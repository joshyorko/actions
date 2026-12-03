"""Authenticated recovery views over the managed Runtime SQL authority.

Recovery is a projection and adapter, not another queue or receipt store. Reads
use the managed service's live scope checks; supported interventions are sent
back through that service so its transaction, fences, receipts and audit apply.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from actions.server.foundry.models import FoundryAudit, FoundryRequest
from actions.server.managed_work_items.api import ManagedError
from actions.server.managed_work_items.contracts import (
    Inspect,
    Intervention,
    ItemView,
    ManagedCaller,
    QueueRef,
)

_RECEIPT_OPERATIONS = (
    "managed-work-items/v1/items.claim",
    "managed-work-items/v1/items.cancel",
    "managed-work-items/v1/items.complete",
    "managed-work-items/v1/items.enqueue",
    "managed-work-items/v1/items.retry",
    "managed-work-items/v1/items.renew",
    "managed-work-items/v1/reviews.decide",
)
_MAX_RECEIPTS = 128


@dataclass(frozen=True)
class RecoveryReceipt:
    operation: str
    request_id: str
    audit_id: str
    created_ms: str


@dataclass(frozen=True)
class ManagedRecoveryRecord:
    item: ItemView
    receipts: tuple[RecoveryReceipt, ...]
    next_after: str | None


class ManagedRuntimeRecovery:
    """Recover reviewed managed items without creating a second authority."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.db = service.db

    def read(
        self,
        caller: ManagedCaller,
        queue: QueueRef,
        item_id: str,
        *,
        after: str | None = None,
        limit: int = 50,
    ) -> ManagedRecoveryRecord:
        """Read a page of retained receipts by request ID after checking live grants."""
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= _MAX_RECEIPTS
        ):
            raise ValueError("receipt limit out of range")
        if after is not None and str(UUID(after)) != after:
            raise ValueError("invalid request cursor")
        with self.db.connect(), self.db.transaction():
            page = self.service.call(
                caller,
                Inspect(operation="items.get", queue=queue, item_id=item_id),
            )
            item = ItemView.model_validate_json(json.dumps(page["item"]))
            # These JSON operators work on SQLite and PostgreSQL. PostgreSQL
            # stores the canonical receipt as text and needs the explicit cast.
            receipt = (
                "CAST(result_json AS jsonb)"
                if self.db.backend_name == "postgresql"
                else "result_json"
            )
            paths = (
                "-> 'result' -> 'item' ->> 'id'",
                "-> 'result' -> 'review' ->> 'work_item_id'",
                "-> 'command' ->> 'item_id'",
                "-> 'command' -> 'claim' ->> 'item_id'",
            )
            matches = " OR ".join(f"{receipt} {path} = ?" for path in paths)
            rows = self.db.select(
                FoundryRequest,
                "SELECT * FROM foundry_request WHERE workspace_id=? "
                "AND operation IN (?,?,?,?,?,?,?) AND id>? "
                f"AND ({matches}) ORDER BY id LIMIT ?",
                [
                    str(queue.workspace_id.root),
                    *_RECEIPT_OPERATIONS,
                    after or "",
                    *([item_id] * len(paths)),
                    limit + 1,
                ],
            )
            receipts = []
            for row in rows[:limit]:
                retained = json.loads(row.result_json)
                if retained.get("schema") != "actions.managed-work-items/request/v1":
                    raise ManagedError("storage_unavailable")
                if retained["command"]["queue"] != queue.model_dump(mode="json"):
                    continue
                audits = self.db.select(
                    FoundryAudit,
                    "SELECT * FROM foundry_audit WHERE foundry_request_id=? LIMIT 2",
                    [row.id],
                )
                if len(audits) != 1:
                    raise ManagedError("storage_unavailable")
                audit = audits[0]
                if (
                    audit.principal_id != row.principal_id
                    or audit.operation != row.operation
                    or audit.workspace_id != row.workspace_id
                    or audit.deployment_id != str(queue.deployment.deployment_id.root)
                    or audit.from_revision_id != queue.deployment.revision_id.root
                    or audit.to_revision_id != queue.deployment.revision_id.root
                ):
                    raise ManagedError("storage_unavailable")
                receipts.append(
                    RecoveryReceipt(
                        operation=row.operation.removeprefix("managed-work-items/v1/"),
                        request_id=row.id,
                        audit_id=audit.id,
                        created_ms=audit.created_ms,
                    )
                )
        cursor = rows[limit - 1].id if len(rows) > limit else None
        return ManagedRecoveryRecord(
            item=item, receipts=tuple(receipts), next_after=cursor
        )

    def mutate(self, caller: ManagedCaller, command: Intervention) -> dict[str, Any]:
        """Delegate supported reviewed retry/cancel to canonical service authority."""
        if not isinstance(command, Intervention) or command.operation not in (
            "items.retry",
            "items.cancel",
        ):
            raise ManagedError("unsupported_operation")
        return self.service.call(caller, command)
