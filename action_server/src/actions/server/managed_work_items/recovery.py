"""Authenticated recovery views over the managed Runtime SQL authority.

Recovery is a projection and adapter, not another queue or receipt store. Reads
use the managed service's live scope checks; supported interventions are sent
back through that service so its transaction, fences, receipts and audit apply.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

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
    idempotency_key: str
    created_ms: str


@dataclass(frozen=True)
class ManagedRecoveryRecord:
    item: ItemView
    receipts: tuple[RecoveryReceipt, ...]


class ManagedRuntimeRecovery:
    """Recover reviewed managed items without creating a second authority."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.db = service.db

    def read(
        self, caller: ManagedCaller, queue: QueueRef, item_id: str
    ) -> ManagedRecoveryRecord:
        """Read one authorized item and its sanitized, retained mutation history."""
        with self.db.connect():
            page = self.service.call(
                caller,
                Inspect(operation="items.get", queue=queue, item_id=item_id),
            )
            item = ItemView.model_validate(page["item"])
            rows = self.db.select(
                FoundryRequest,
                "SELECT * FROM foundry_request WHERE workspace_id=? AND operation IN (?,?,?,?,?,?,?) AND result_json LIKE ? ORDER BY id LIMIT ?",
                [
                    str(queue.workspace_id.root),
                    *_RECEIPT_OPERATIONS,
                    f"%{item_id}%",
                    _MAX_RECEIPTS + 1,
                ],
            )
            if len(rows) > _MAX_RECEIPTS:
                raise ManagedError("storage_unavailable")
            receipts = []
            for row in rows:
                try:
                    retained = json.loads(row.result_json)
                    command = retained["command"]
                    result = retained["result"]
                    if command["queue"] != queue.model_dump(mode="json"):
                        continue
                    result_item = result.get("item")
                    result_id = (
                        result_item.get("id") if isinstance(result_item, dict) else None
                    )
                    review = result.get("review")
                    if result_id is None and isinstance(review, dict):
                        result_id = review.get("work_item_id")
                    command_id = command.get("item_id")
                    if command_id is None and isinstance(command.get("claim"), dict):
                        command_id = command["claim"].get("item_id")
                    if item_id not in (result_id, command_id):
                        continue
                    audit = self.db.select(
                        FoundryAudit,
                        "SELECT * FROM foundry_audit WHERE foundry_request_id=? AND workspace_id=? AND operation=? LIMIT 2",
                        [row.id, str(queue.workspace_id.root), row.operation],
                    )
                    if len(audit) != 1 or audit[0].principal_id != row.principal_id:
                        raise ValueError("managed recovery audit is not unique")
                    receipts.append(
                        RecoveryReceipt(
                            operation=row.operation.removeprefix("managed-work-items/v1/"),
                            request_id=row.id,
                            audit_id=audit[0].id,
                            idempotency_key=row.idempotency_key,
                            created_ms=audit[0].created_ms,
                        )
                    )
                except ManagedError:
                    raise
                except Exception:
                    raise ManagedError("storage_unavailable") from None
        receipts.sort(key=lambda receipt: (receipt.created_ms, receipt.request_id))
        return ManagedRecoveryRecord(item=item, receipts=tuple(receipts))

    def mutate(
        self, caller: ManagedCaller, command: Intervention
    ) -> dict[str, Any]:
        """Delegate supported reviewed retry/cancel to canonical service authority."""
        if not isinstance(command, Intervention) or command.operation not in (
            "items.retry",
            "items.cancel",
        ):
            raise ManagedError("unsupported_operation")
        return self.service.call(caller, command)
