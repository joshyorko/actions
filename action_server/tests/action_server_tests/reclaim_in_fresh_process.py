"""Child process for the managed SQLite claim-recovery boundary test."""
import json
import os
import sys

from actions.server._database import Database
from actions.server._models import get_all_model_classes
from actions.server.data_queries.review import InvoiceReviewService
from actions.server.data_queries.service import InvoiceQueryService
from actions.server.managed_work_items.authorization import SqlQueueAuthorization
from actions.server.managed_work_items.contracts import Claim, ManagedCaller, QueueRef
from actions.server.managed_work_items.sql_service import SQLManagedWorkItemsService
from actions.server.run_outputs.service import RunOutputService
from actions.server.run_outputs.types import Actor


def main():
    db = Database(sys.argv[1])
    db.initialize(get_all_model_classes())
    outputs = RunOutputService(db, {})
    reviews = InvoiceReviewService(InvoiceQueryService(outputs, {}))
    service = SQLManagedWorkItemsService(reviews, SqlQueueAuthorization(db))
    caller = ManagedCaller(actor=Actor(principal_id=sys.argv[2]), worker_id=sys.argv[3])
    queue = QueueRef.model_validate_json(sys.argv[4])
    command = Claim(
        operation="items.claim",
        queue=queue,
        idempotency_key=sys.argv[5],
        lease_seconds=120,
    )
    result = service.call(caller, command)
    print(
        json.dumps(
            {"pid": os.getpid(), "claim": result["claim"]},
            sort_keys=True,
            separators=(",", ":"),
        )
    )


if __name__ == "__main__":
    main()
