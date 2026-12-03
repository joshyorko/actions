"""Managed Runtime recovery composes over canonical item and receipt rows."""

import pytest
from action_server_tests import test_invoice_review as review_fixtures
from action_server_tests import test_managed_work_items_admission as admission_fixtures
from action_server_tests import test_managed_work_items_runtime as http_fixtures

from actions.server.data_queries.review_models import FencedWorkItem
from actions.server.foundry.models import FoundryAccessGrant, FoundryRequest
from actions.server.managed_work_items.api import ManagedError
from actions.server.managed_work_items.authorization import SqlQueueAuthorization
from actions.server.managed_work_items.contracts import Decide, Intervention, QueueRef
from actions.server.managed_work_items.sql_service import SQLManagedWorkItemsService

pytestmark = review_fixtures.pytestmark
provider = admission_fixtures.provider
reviewed = review_fixtures.reviewed


def _service(reviewed):
    db, _, queries, *_ = reviewed
    from actions.server.data_queries.review import InvoiceReviewService

    return SQLManagedWorkItemsService(
        InvoiceReviewService(queries), SqlQueueAuthorization(db)
    )


def _approved_item(reviewed):
    db, _, _, reviews, _, scope, _, snapshot = reviewed
    _, caller, queue_json, proposal = http_fixtures.configured(reviewed)
    queue = QueueRef.model_validate(queue_json)
    service = _service(reviewed)
    service.call(
        caller,
        Decide(
            operation="reviews.decide",
            queue=queue,
            idempotency_key="recovery-approve",
            proposal=proposal,
            decision="approve",
        ),
    )
    result = service.call(
        caller,
        admission_fixtures._enqueue(reviews, scope, proposal, snapshot),
    )
    return db, service, caller, queue, result["item"]["id"]


def test_recovery_reads_item_and_sanitized_receipts_from_shared_sql(reviewed):
    db, service, caller, queue, item_id = _approved_item(reviewed)

    record = service.recovery.read(caller, queue, item_id)

    assert record.item.id == item_id
    assert {receipt.operation for receipt in record.receipts} == {
        "reviews.decide",
        "items.enqueue",
    }
    with pytest.raises(ValueError, match="receipt limit"):
        service.recovery.read(caller, queue, item_id, limit=True)
    first = service.recovery.read(caller, queue, item_id, limit=1)
    assert first.next_after
    last = service.recovery.read(
        caller, queue, item_id, after=first.next_after, limit=1
    )
    assert last.next_after is None
    assert first.receipts + last.receipts == record.receipts
    assert all(receipt.audit_id and receipt.request_id for receipt in record.receipts)
    assert service.recovery.db is service.db is db
    assert len(db.all(FoundryAccessGrant)) > 0


def test_recovery_requires_live_read_authority(reviewed):
    db, service, caller, queue, item_id = _approved_item(reviewed)
    with db.transaction():
        db.execute(
            "DELETE FROM foundry_access_grant WHERE principal_id=?",
            [caller.actor.principal_id],
        )

    with pytest.raises(ManagedError, match="forbidden"):
        service.recovery.read(caller, queue, item_id)


def test_recovery_mutations_delegate_or_reject(reviewed):
    db, service, caller, queue, item_id = _approved_item(reviewed)
    row = db.first(
        FencedWorkItem, "SELECT * FROM fenced_work_item WHERE id=?", [item_id]
    )
    cancelled = service.recovery.mutate(
        caller,
        Intervention(
            operation="items.cancel",
            queue=queue,
            idempotency_key="recovery-cancel",
            item_id=item_id,
            expected_epoch=row.claim_epoch,
            reason="operator recovery",
        ),
    )
    assert cancelled["item"]["business_state"] == "cancelled"
    assert any(
        request.idempotency_key == "recovery-cancel"
        for request in db.all(FoundryRequest)
    )

    with pytest.raises(ManagedError, match="unsupported_operation"):
        service.recovery.mutate(caller, object())
