"""Managed SQL claim expiry/recovery across a fresh Runtime process."""
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from action_server_tests import test_invoice_review as fixture_source
from action_server_tests.test_managed_work_items_sql_service import _queue
from actions.work_items._fencing import ClaimRejected, WorkItemClaim
from actions.work_items._types import State

from actions.server._models import Run
from actions.server.data_queries.review_models import FencedWorkItem, InvoiceReview
from actions.server.foundry.models import FoundryAccessGrant
from actions.server.foundry.sql_authorization import reference_grant_subject
from actions.server.managed_work_items.api import ManagedError
from actions.server.managed_work_items.authorization import SqlQueueAuthorization
from actions.server.managed_work_items.contracts import (
    Claim,
    ManagedCaller,
    Permission,
    Renew,
)
from actions.server.managed_work_items.sql_service import SQLManagedWorkItemsService
from actions.server.run_outputs.models import RunAttempt

pytest_plugins = ["action_server_tests.foundry_fixtures"]
provider = fixture_source.provider
postgresql_database = fixture_source.postgresql_database
reviewed = fixture_source.reviewed


@pytest.mark.parametrize("reviewed", ["sqlite"], indirect=True)
@pytest.mark.parametrize("provider", ["duckdb"], indirect=True)
def test_expired_managed_claim_is_reclaimed_by_fresh_process(reviewed, tmp_path):
    db, _, _, reviews, actor, scope, handle, _ = reviewed
    proposal = reviews.offer(actor, scope, handle)
    reviews.decide(actor, scope, proposal, "approve")
    queue = _queue(reviews, scope)
    workspace = str(queue.workspace_id.root)
    permissions = json.dumps([Permission.READ.value, Permission.CLAIM.value])
    with db.transaction():
        for kind, subject in (
            ("workspace", workspace),
            ("reference", reference_grant_subject(queue.deployment)),
        ):
            db.insert(
                FoundryAccessGrant(
                    str(uuid4()),
                    workspace,
                    actor.principal_id,
                    kind,
                    subject,
                    permissions,
                )
            )

    service = SQLManagedWorkItemsService(reviews, SqlQueueAuthorization(db))
    first_worker = str(uuid4())
    first = service.call(
        ManagedCaller(actor=actor, worker_id=first_worker),
        Claim(
            operation="items.claim",
            queue=queue,
            idempotency_key="w2-first-process-claim",
            lease_seconds=120,
        ),
    )["claim"]
    retained_review = db.all(InvoiceReview)
    run_count = len(db.all(Run))
    attempt_count = len(db.all(RunAttempt))
    with db.transaction():
        db.update_by_id(FencedWorkItem, first["item_id"], {"claim_deadline_ms": "0"})

    child_home = tmp_path / "child-home"
    child_temp = tmp_path / "child-temp"
    child_home.mkdir()
    child_temp.mkdir()
    second_worker = str(uuid4())
    child_env = {
        "HOME": str(child_home),
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": str(child_temp),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    child_script = Path(__file__).with_name("reclaim_in_fresh_process.py")
    child = subprocess.run(
        [
            sys.executable,
            str(child_script),
            str(db.db_path),
            actor.principal_id,
            second_worker,
            queue.model_dump_json(),
            "w2-second-process-reclaim",
        ],
        cwd=tmp_path,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    recovered = json.loads(child.stdout)["claim"]
    assert json.loads(child.stdout)["pid"] != os.getpid()
    assert recovered["item_id"] == first["item_id"]
    assert recovered["owner_id"] == second_worker
    assert recovered["epoch"] == first["epoch"] + 1

    with pytest.raises(ManagedError, match="stale_claim"):
        service.call(
            ManagedCaller(actor=actor, worker_id=first_worker),
            Renew(
                operation="items.renew",
                queue=queue,
                idempotency_key="w2-stale-first-owner-renew",
                claim=first,
                lease_seconds=30,
            ),
        )
    fresh = service.call(
        ManagedCaller(actor=actor, worker_id=second_worker),
        Renew(
            operation="items.renew",
            queue=queue,
            idempotency_key="w2-fresh-owner-renew",
            claim=recovered,
            lease_seconds=120,
        ),
    )
    assert fresh["claim"] == recovered

    stale = WorkItemClaim(first["item_id"], first_worker, first["epoch"])
    with pytest.raises(ClaimRejected):
        reviews.queue(scope).finish_fenced(
            stale, State.DONE, outputs=({"stale": True},)
        )
    assert db.all(InvoiceReview) == retained_review
    current = db.first(
        FencedWorkItem,
        "SELECT * FROM fenced_work_item WHERE id=? AND workspace_id=? AND queue_name=?",
        [first["item_id"], workspace, queue.queue_id],
    )
    assert current.claim_owner == second_worker
    assert current.claim_epoch == recovered["epoch"]
    assert len(db.all(FencedWorkItem)) == 1
    assert len(db.all(Run)) == run_count
    assert len(db.all(RunAttempt)) == attempt_count
